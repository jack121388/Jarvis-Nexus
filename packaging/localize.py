"""Emit Inno Setup and AppKit resources into the native staging directories.

Run python packaging/localize.py --windows PATH --macos PATH before compiling.
The language codes passed to Jarvis come from the desktop selector itself.
"""
import argparse
import ast
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DESKTOP = ROOT.parent / "src/jarvis/desktop"
DEFAULT = "zh-CN"
INNO = {
    "zh-CN": "ChineseSimplified", "zh-TW": "ChineseTraditional", "zh-HK": "ChineseTraditional",
    "ar": "Arabic", "bg-BG": "Bulgarian", "ca-ES": "Catalan", "cs-CZ": "Czech",
    "da-DK": "Danish", "de-DE": "German", "es-ES": "Spanish", "es-419": "Spanish",
    "fi-FI": "Finnish", "fr-FR": "French", "fr-CA": "French", "hu-HU": "Hungarian",
    "hy-AM": "Armenian", "is-IS": "Icelandic", "it-IT": "Italian", "ja-JP": "Japanese",
    "ko-KR": "Korean", "lt": "Lithuanian", "nb-NO": "Norwegian", "nl-NL": "Dutch",
    "pl-PL": "Polish", "pt-PT": "Portuguese", "pt-BR": "BrazilianPortuguese",
    "ru-RU": "Russian", "sk-SK": "Slovak", "sl-SI": "Slovenian", "sv-SE": "Swedish",
    "ta-IN": "Tamil", "th-TH": "Thai", "tr-TR": "Turkish", "uk-UA": "Ukrainian",
}
APPKIT = (
    "InstallTitle", "MacLocation", "InstallOpen", "Installing", "QuitFirst", "QuitDetail",
    "StartFailed", "StartDetail", "InstallFailed", "InstallDetail", "Installed", "OpenManually",
)
WIZARD = (
    "WizardSelectDir", "SelectDirDesc", "SelectDirLabel3", "SelectDirBrowseLabel",
    "WizardReady", "ReadyLabel1", "ReadyLabel2a", "ReadyLabel2b", "ConfirmUninstall",
)
# When Inno Setup has no native language file, supply the ordinary wizard screens.
CONTROLS = (
    "ButtonBack", "ButtonNext", "ButtonInstall", "ButtonNewFolder", "BrowseDialogTitle",
    "BrowseDialogLabel", "ExitSetupTitle", "ExitSetupMessage", "StatusCreateDirs",
    "StatusExtractFiles", "StatusCreateIcons", "StatusCreateIniEntries", "StatusSavingUninstall",
    "StatusRunProgram", "StatusRollback",
)


def catalog():
    # Read static names without importing Qt into the build environment.
    tree = ast.parse((DESKTOP / "i18n.py").read_text(encoding="utf-8"))
    names = ast.literal_eval(next(node.value for node in tree.body if isinstance(node, ast.Assign)
                                 and getattr(node.targets[0], "id", "") == "LANGUAGES"))
    messages = json.loads((ROOT / "installer_messages.json").read_text(encoding="utf-8"))
    if names.keys() != messages.keys():
        raise ValueError("Installer languages differ from the desktop")
    buttons = {"ButtonOK": "确定", "ButtonCancel": "取消", "ButtonYes": "是", "ButtonNo": "否", "Close": "关闭"}
    with (DESKTOP / "assets/languages.jsonl").open(encoding="utf-8") as stream:
        translated = {}
        for row in stream:
            tag, data = json.loads(row)
            translated[tag] = {v: data[v] for v in buttons.values() if v in data}
    for code in dict.fromkeys([DEFAULT, *names]):
        original = messages[code]
        if (original.keys() != messages[DEFAULT].keys() or
                not all(isinstance(v, str) and v.strip() for v in original.values())):
            raise ValueError(f"Incomplete installer text for {code}")
        labels = {} if code == DEFAULT else {**translated["en-US"], **translated[code]}
        yield dict(Code=code, Name=names[code], **original,
                   **{key: labels.get(text, text) for key, text in buttons.items()})


def windows(rows):
    languages, options, messages, custom = [], [], [], []
    for row in rows:
        code = row["Code"]
        ident = code.replace("-", "").lower()
        if not ident.isalnum() or not ident.isascii():
            raise ValueError(f"Invalid locale name {code}")
        resource = "Languages\\" + INNO[code] if code in INNO else "Default"
        languages.append(f'Name: "{ident}"; MessagesFile: "compiler:{resource}.isl"')
        options.append(f'{ident}.LanguageName={row["Name"]}')
        if code in ("ar", "fa", "ur"):
            options.append(f"{ident}.RightToLeft=yes")
        overrides = {}
        if code in (DEFAULT, "en-US") or code not in INNO:
            overrides.update({k: row[k] for k in WIZARD})
        if code == DEFAULT:
            overrides.update(SelectLanguageTitle="Jarvis", SelectLanguageLabel="选择语言 / Choose a language")
        if code not in INNO and code != "en-US":
            overrides.update({k: row[k] for k in CONTROLS})
            overrides.update(
                SetupAppTitle=row["InstallTitle"], SetupWindowTitle=row["InstallTitle"].replace("Jarvis", "%1"),
                ButtonOK=row["ButtonOK"], ButtonCancel=row["ButtonCancel"],
                ButtonYes=row["ButtonYes"], ButtonNo=row["ButtonNo"],
                ButtonBrowse=row["ButtonBrowse"] + "…", ButtonWizardBrowse=row["ButtonBrowse"] + "…",
                ReadyMemoDir=row["WizardSelectDir"], WizardInstalling=row["Installing"],
                InstallingLabel=row["Installing"], StatusCreateRegistryEntries=row["StatusCreateIniEntries"],
                DiskSpaceMBLabel=row["DiskSpaceMBLabel"] + " [mb] MB",
                DiskSpaceGBLabel=row["DiskSpaceMBLabel"] + " [gb] GB",
            )
        messages.extend(f"{ident}.{key}={value}" for key, value in overrides.items())
        for key, value in row.items():
            if key in APPKIT + WIZARD + CONTROLS or key in (
                    "Name", "ButtonBrowse", "DiskSpaceMBLabel", "ButtonOK", "ButtonCancel",
                    "ButtonYes", "ButtonNo", "Close"):
                continue
            custom.append(f"{ident}.Jarvis{key}={value}")
    if any("\n" in s or "\r" in s or "\0" in s for s in (*languages, *options, *messages, *custom)):
        raise ValueError("Unexpected line break in installer language table")
    return "\n".join(("[Languages]", *languages, "[LangOptions]", *options, "[Messages]", *messages,
                      "[CustomMessages]", *custom, ""))


def macos(rows):
    def literal(value):
        return "@" + json.dumps(value, ensure_ascii=False)
    lines = ["static NSArray<NSDictionary<NSString *, NSString *> *> *JRInstallLanguages(void) {",
             "    return @["]
    for row in rows:
        fields = ("Name", "Code", "Close", "ButtonCancel", *APPKIT)
        lines.append("        @{" + ", ".join(literal(k) + ": " + literal(row[k]) for k in fields) + "},")
    return "\n".join((*lines, "    ];", "}", ""))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--windows", type=Path)
    parser.add_argument("--macos", type=Path)
    args = parser.parse_args()
    if not args.windows and not args.macos:
        parser.error("Specify at least one staging directory")
    rows = list(catalog())
    for folder, name, render, encoding in (
            (args.windows, "InstallerLanguages.iss", windows, "utf-8-sig"),
            (args.macos, "InstallerLanguages.h", macos, "utf-8")):
        if folder:
            folder.mkdir(parents=True, exist_ok=True)
            (folder / name).write_bytes(render(rows).encode(encoding))


if __name__ == "__main__":
    main()
