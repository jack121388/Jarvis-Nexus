"""Closed phrase vocabulary for local workflow drafts.

Names, branch IDs and quoted paths are removed before this scanner. Keep only
known words and reject the whole request on an unrecognized fragment. A known
verb inside a longer instruction isn't permission to ignore the rest.
"""

from __future__ import annotations

import re
import unicodedata

from ..values import require
from ._language_time import calendar_token


UNSUPPORTED = "无法安全识别这项操作，请在编辑器中选择支持的步骤"
_TRADITIONAL = {
    "伺服器": "服务器", "作業系統": "系统", "電腦": "电脑", "裝置": "设备", "設備": "设备",
    "運作狀況": "运行情况", "執行狀況": "运行情况", "運行狀況": "运行情况", "運行": "运行", "運作情況": "运行情况",
    "檢查": "检查", "狀態": "状态", "所有專案": "所有项目", "專案": "项目", "項目": "项目",
    "備份": "备份", "下載": "下载", "檔案": "文件", "資料夾": "目录", "路徑": "路径",
    "連線": "连接", "斷開": "断开", "離線": "离线", "上線": "上线", "變更": "变更",
    "透過": "通过", "通過": "通过", "傳送": "发送", "匯報": "汇报", "報告": "报告",
    "儲存庫": "仓库", "倉庫": "仓库", "建置": "构建", "構建": "构建", "測試": "测试",
    "記憶體": "内存", "硬碟": "硬盘", "磁碟": "磁盘", "剩餘": "剩余", "可用空間": "可用空间",
    "電量": "电量", "電池": "电池", "低於": "低于", "高於": "高于", "超過": "超过",
    "每週": "每周", "週末": "周末", "晚間": "晚间", "小時": "小时", "分鐘": "分钟", "點": "点",
    "當": "当", "並": "并",
    "自動": "自动", "手動": "手动", "請": "请", "任務": "任务",
}

# Canonical forms are deliberately small. Grammar, device selection, required
# fields, and the permitted action graph are checked by language.py.
_TERMS = (
    ("当", r"当|when(?:ever)?|if|sobald|wenn|quand|lorsque|lorsqu'|dès que|cuando"),
    ("所有设备", r"(?:所有|全部|每台|各台|三台|全)的?\s*(?:设备|机器|电脑)|all (?:my |the )?(?:devices|hosts|machines|computers)|"
             r"(?:全て|すべて|全部)の(?:デバイス|端末|機器|パソコン)|全(?:デバイス|端末|機器)|"
             r"(?:모든|전체)\s*(?:기기|장치|디바이스|컴퓨터)|(?:alle|aller|allen) (?:geräte[n]?|rechner[n]?|computer[n]?)|"
             r"tous (?:les|mes) (?:appareils|ordinateurs|équipements)|todos (?:los|mis) (?:dispositivos|equipos|ordenadores)"),
    ("服务器", r"服务器|服务端|servers?|サーバー?|서버|serveur|servidor"),
    ("Windows", r"微软电脑|windows|win|윈도우(?:즈)?|ウィンドウズ"),
    ("Mac", r"苹果电脑|mac(?:os|book)?|맥북|맥"),
    ("设备", r"设备|电脑|机器|devices?|hosts?|machines?|computers?|デバイス|機器|端末|기기|장치|디바이스|"
           r"gerät|rechner|appareil|ordinateur|dispositivo|equipo"),
    ("自动选择", r"自动选择|自动分配|auto[ -]?select"),
    ("手动", r"手动|手工|manual(?:ly| trigger)?|手動|수동|manuell|manuellement|manualmente"),
    ("任意主任务", r"(?:所有|任意|任何|每个|全部)(?:的|一个)?主?任务|(?:all|any|every) (?:primary )?tasks?|"
                r"(?:いずれか|すべて|任意)の(?:メイン)?タスク|(?:모든|어떤|임의의) (?:기본 |주 )?작업|"
                r"jede(?:r)? (?:haupt)?aufgabe|n'importe quelle tâche|cualquier tarea"),
    ("任务", r"主?任务|(?:primary )?task|(?:メイン)?タスク|작업|(?:haupt)?aufgabe|tâche|tarea"),
    ("下载", r"下载(?:任务)?|download(?: task|s|ing)?|ダウンロード|다운로드|téléchargement|descarga"),
    ("完成", r"已?(?:完成|结束|完毕|好)|complet(?:es?|ed|ion)|finish(?:es|ed)?|done|"
           r"完了|終わ(?:ったら|ると)|완료|끝나면|abgeschlossen|beendet|fertig|"
           r"terminé(?:e)?|fini(?:e)?|termin(?:e|a|ado|ada)|finali(?:ce|za|zado|zada)|complet(?:e|a|ado|ada)"),
    ("文件", r"文件(?:夹)?|目录|files?|folders?|director(?:y|ies)|ファイル|フォルダ(?:ー)?|ディレクトリ|파일|폴더|"
           r"datei|ordner|verzeichnis|fichier|dossier|archivo|carpeta"),
    ("上线", r"上线|重新连接|恢复连接|(?:comes?|go(?:es)?|is|back) online|(?:re)?connects?|online(?: geht| kommt)?|"
           r"オンライン|再接続|接続|온라인|다시 연결|연결되면|se (?:re)?connecte|en ligne|"
           r"se (?:re)?conect[ae]|en línea"),
    ("离线", r"离线|掉线|断开连接|(?:go(?:es)?|is|comes?) offline|disconnects?|offline(?: geht)?|"
           r"オフライン|切断|오프라인|연결이 끊기면|연결 끊김|se déconnecte|hors ligne|se desconect[ae]|sin conexión"),
    ("GitHub", r"github(?:-repository)?"),
    ("仓库", r"仓库|(?:public )?repos?(?:itory|itories)?|リポジトリ|저장소|repository|dépôt|repositorio"),
    ("更新", r"有?(?:更新|变动|变化|变更|修改|推送|提交)|push(?:es|ed)?|updat(?:es?|ed)|changes?|changed|"
           r"commits?|変更|変化|更新|업데이트|변경|바뀌면|aktualisiert|geändert|ändert|"
           r"mis(?:e)? à jour|modifié(?:e)?|cambia|cambie|actuali(?:ce|za|zado)"),
    ("拉取", r"拉取|pull|fetch|プル|取得|가져오(?:기|고)|herunterladen|récup[èe]r(?:e|er)|descarga el código"),
    ("克隆", r"克隆|clone"),
    ("构建", r"构建|编译|build|compile|ビルド|빌드|kompilieren|compiler|compilar"),
    ("测试", r"测试|tests?|testing|テスト|테스트|testen|tester|probar"),
    ("备份", r"备份|back ?up|バックアップ|백업|sichere|sichern|sauvegard(?:e|er)|"
           r"haz una copia de seguridad|hacer una copia de seguridad|copia de seguridad|respalda"),
    ("同步", r"(?:单向)?同步|sync(?:hronize)?"),
    ("校验", r"校验|验证文件|verify|checksum"),
    ("重启", r"重启|重新启动|restart"),
    ("Jarvis 服务", r"jarvis\s*(?:服务器)?(?:服务(?!器)|service)"),
    ("检查", r"检查|巡检|体检|健康|运行情况|health(?: check)?|inspect|check|monitor|"
           r"確認|チェック|点検|健康状態|稼働状況|動作状況|확인|점검|검사|"
           r"(?:über)?prüf(?:en|e)?|kontrollier(?:e|en)|gesundheitszustand|"
           r"vérifi(?:e|er|ez)|contrôl(?:e|er)|surveill(?:e|er)|comprueba|comprobar|revis(?:a|ar)|verific(?:a|ar)"),
    ("诊断", r"诊断|排查|diagnose|investigate|調査|調べて|診断|진단|untersuche|diagnostiquer|investiga"),
    ("原因", r"(?:根本)?原因|(?:root )?cause|원인|ursache|causa"),
    ("通知", r"发送(?:一条)?通知|通知|提醒|告知|告诉我|发消息|汇报|报告|notify|alert|report|let me know|send (?:me )?a notification|"
           r"知らせて?|教えて|報告|알려|알림|통지|보고|"
           r"benachrichtigen?|informiere|melde|bescheid geben|"
           r"pr[ée]ven(?:ir|ez)|pr[ée]viens|avertis|notifi(?:e|er)|alerte|envoie-moi une notification|"
           r"av[ií]sa(?:me)?|notif[ií]ca(?:me)?|inf[oó]rma(?:me)?|avisar(?:me)?"),
    ("微信", r"微信|wechat|weixin|위챗"),
    ("钉钉", r"钉钉|dingtalk"),
    ("CPU", r"cpu|处理器|processor|プロセッサ|prozessor|processeur|procesador"),
    ("GPU", r"gpu|显卡"),
    ("内存", r"内存|memory|ram|メモリ|메모리|arbeitsspeicher|mémoire|memoria"),
    ("磁盘", r"磁盘|硬盘|存储空间|disk(?: space)?|ディスク|ハードディスク|디스크|"
           r"festplatte(?:nspeicher)?|speicherplatz|espace disque|disque|disco"),
    ("电量", r"电池|电量|battery(?: level)?|バッテリー|電池|배터리|akku(?:stand|ladung)?|batterie|bater[ií]a"),
    ("剩余", r"剩余|可用|空闲|空余|remaining|free|available|空き(?:容量|領域)?|残り|残量|남은|여유|"
           r"frei(?:e|er|en|es|em)?|verfügbar(?:e|er|en|es|em)?|disponible|libre"),
    ("使用率", r"已用|使用率|占用(?:率)?|used|usage|utili[sz]ation|使用量|사용(?:률|량)|"
            r"auslastung|nutzung|utilisation|uso"),
    ("不低于", r"不低于|不少于|至少|达到|大于等于|>=|≥|at least|以上|이상|mindestens|au moins|al menos"),
    ("不超过", r"不超过|不高于|至多|小于等于|<=|≤|at most|以下|이하|höchstens|au plus|como máximo"),
    ("不足", r"不足"),
    ("低于", r"少于|低于|小于|<|below|under|less than|未満|を下回(?:ると|ったら|る)|미만|보다 낮|"
           r"unter|weniger als|moins de|sous|inférieur(?:e)? à|en dessous de|menos de|por debajo de(?:l)?|"
           r"inferior al?|(?:baja|cae|caiga|baje) del?"),
    ("超过", r"超过|高于|大于|>|above|over|more than|exceeds?|超え(?:たら|ると|る)|초과|"
           r"mehr als|über(?=\s*[0-9])|plus de|supérieur(?:e)? à|m[aá]s de|por encima de|superior al?"),
    ("项目", r"(?:我的)?(?:所有|全部)?项目|(?:all (?:my )?)?projects?|"
           r"(?:全ての|すべての)?プロジェクト|(?:모든 )?프로젝트|(?:alle (?:meine )?|aller )?projekte|"
           r"(?:tous mes )?projets?|(?:todos mis )?proyectos?"),
    ("状态", r"状态|状况|status|condition|状態|상태|zustand|état|estado"),
    ("到", r"到|至|->|into|onto"),
    ("并", r"并且?|然后|接着|then"),
    ("或", r"或|or|oder|ou|o"),
    ("", r"请帮我|请|麻烦|帮我|给我|向我|我|在|对|把|将|从|所有的|的|于|时|時|後|后|通过|用|"
         r"每次|运行|自动|执行|指定|公开|本地|路径|目录下|空间|容量|资源|结果|情况|代码|与|和|及|上|为|里|中|了|"
         r"please|would you|once the|after|as soon as|every|on|at|of|all my|the|any|my|me|a|an|is|has|"
         r"and|from|via|through|using|by|for|with|in|automatically|specified|public|local|code|source|run|results?|"
         r"falls?|drops?|goes|rises?|space|level|usage rate|resource(?:s)?|running|performance|"
         r"してください|して下さい|ください|下さい|して|します|する|したら|されたら|された時|されると|されたとき|"
         r"になったら|になった時|になったとき|になると|になれば|したとき|した時|した後|したら|後に|時に|"
         r"とき|の|に|は|で|が|を|と|や|な|から|まで|すぐ|自動で|自動的に|私の|すべての|全ての|容量|"
         r"해 주세요|해 줘|해주세요|해줘|하세요|해요|해|줘|주세요|하고|되면|될 때|된 후|일 때|이면|면|"
         r"에서|으로|까지|로|에|의|가|이|를|을|는|은|및|와|과|시|모든|내|공간|용량|자동으로|"
         r"bitte|nach|jeden|jede|am|um|uhr|auf|im|des|der|den|dem|die|das|für|mir|mich|und|ist|sind|"
         r"wird|geht|kommt|sich|fällt|sinkt|steigt|überschreitet|per|mit|von|über|meine(?:r|n)?|automatisch|"
         r"si|chaque|tous les|toutes les|à|de|du|des|le|la|les|l'|d'|"
         r"un|une|sur|dans|est|sont|se|s'|passe|tombe|atteint|et|par|moi|mes|mon|ma|automatiquement|"
         r"cada|todos los|los|las|el|al|del|por|en|y|mis|mi|una|está|esté|sea|baja|cae|caiga|baje|tenga|"
         r"espacio|queda|quede|automáticamente"),
)
_PHRASES = tuple((re.compile("(?:" + pattern + r")(?!(?<=[a-zÀ-ž])[a-zÀ-ž])", re.I), word)
                 for word, pattern in _TERMS)
_VALUE = re.compile(r"(?i:[0-9a-f]{64}|[0-9a-f]{32}|sha-?256|python|cmake|ctest|校验值|哈希|摘要)|"
                    r"[0-9]{1,3}\s*%|百分之[一二两三四五六七八九十]+")
_PUNCT = re.compile(r"[\s,，、。！？!?]+|[.](?=$|\s)|-(?=moi\b)", re.I)


def canonical(text):
    """Fold spelling only, after the caller has protected quoted paths."""
    require(not re.search(r"(?<![a-zA-Z])EST(?![a-zA-Z])", text), UNSUPPORTED)
    text = unicodedata.normalize("NFC", text).replace("’", "'")
    text = re.sub(r"週(?=[一二三四五六日天1-7])", "周", text)
    for old, new in _TRADITIONAL.items():
        text = text.replace(old, new)
    return text


def normalize(text):
    text = canonical(text)
    words = []
    pos = clocks = 0
    while pos < len(text):
        found = _PUNCT.match(text, pos)
        if found:
            pos = found.end()
            continue
        found = _VALUE.match(text, pos)
        if found:
            words.append("CMake 测试" if found[0].lower() == "ctest" else found[0])
            pos = found.end()
            continue
        term = calendar_token(text, pos)
        if term:
            pos, word, is_clock = term
            clocks += int(is_clock)
            require(clocks <= 1, "请给出一个明确的时间，例如早上九点或 21:30")
            words.append(word)
            continue
        for pattern, word in _PHRASES:
            found = pattern.match(text, pos)
            if not found:
                continue
            if word:
                words.append(word)
            pos = found.end()
            break
        else:
            raise ValueError(UNSUPPORTED)
    require(words, UNSUPPORTED)
    return " ".join(words)
