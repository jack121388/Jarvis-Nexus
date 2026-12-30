# SPDX-License-Identifier: LGPL-3.0-only
"""Stage a pinned direct-only MiniRTC tree. No git, network or in-place edits."""
import argparse
import hashlib
from pathlib import Path


COMMIT = "1bd859b1b92b029b4793e07f1be7a4e4f772ea0e"
SOURCE_SHA256 = "a15fab89b492f43d375face4d7ef6a18f12fc9ccfd18b4ea3cc70e8fd7783d1d"
NOTICE = "// Modified for the MiniRTC direct-only AV1 static build, 2026-12-30.\n"


def replace(text, old, new=""):
    if text.count(old) != 1:
        raise ValueError(f"Expected one match for {old!r}")
    return text.replace(old, new, 1)


def span(text, first, stop, replacement=""):
    """Replace [first, stop) using anchors in the verified upstream text."""
    start = text.index(first)
    end = text.index(stop, start + len(first)) if stop else len(text)
    return text[:start] + replacement + text[end:]


def public_api(text):
    text = span(text, " * Zero-initialize", " * Callbacks may run", """\
 * Direct-only static build. Select MiniRtcVideoCodecAV1, register outgoing
 * streams, then call MiniRtcInitDirectPeer and MiniRtcStartDirectSession.
 * Forward signals over an authenticated channel. Wait for secure connection
 * status before submitting NV12 video or application data.
 *
""")
    text = span(text, "/// Supply Android", "// -------------")
    text = replace(text, "Initialization checks the signaling endpoint. ", "")
    text = span(text, "/// Create a peer with a proxy", "/// Store this peer's ICE")
    text = span(text, "/**\n * @brief Read configuration", "/// Read immediately")
    text = replace(text, "peer creation, stream registration or MiniRtcInit",
                   "peer creation or stream registration")
    text = span(text, "/**\n * @brief Update the parameters", "/**\n * @brief Stop the peer")
    text = span(text, "// Signaling and remote sessions", "// Stream registration")
    text = span(text, " Browser sessions map ordinary streams", " * own payload serialization",
                " Applications\n")
    text = span(text, "/// Check the proxy", "/// Validate a numeric")
    text = replace(text, "Call after MiniRtcInit;", "Call after MiniRtcInitDirectPeer;")
    return span(text, "// Legacy connection settings", "#ifdef __cplusplus")


def signaling_header(text):
    text = span(text, " * @brief Built-in signaling", " */", " * @brief ICE failure callback and session types.\n")
    text = span(text, "// Built-in signaling transport", "/// Optional. Set before initialization.")
    text = span(text, "/** Check an authenticated socket", "typedef enum MiniRtcSessionEvent")
    return span(text, "typedef void (*MiniRtcOnSessionEvent)", "#ifdef __cplusplus")


def inner_api(text):
    text = replace(text, '#include "ws_client.h"\n')
    text = replace(text, "if (!params || codec > MiniRtcVideoCodecH264Only) return nullptr;",
                   "if (!params || params->use_cfg_file || codec != MiniRtcVideoCodecAV1 ||\n"
                   "      params->on_receive_encoded_video) return nullptr;")
    text = span(text, "#ifdef USE_LIBDATACHANNEL_CONNECTION", "  startup_error = {};",
                "  peer_ptr->peer_connection = new PeerConnection();\n")
    text = span(text, "MiniRtcPeerPtr* MiniRtcCreatePeerWithSignalingProxy", "void MiniRtcDestroyPeer")
    text = span(text, "int MiniRtcInit(", "int MiniRtcInitDirectPeer(")
    text = span(text, "int MiniRtcJoinConnection(", "int MiniRtcAddVideoStream(")
    text = span(text, "int MiniRtcSendSignalMessage(", "void MiniRtcSetVerificationClock(")
    return span(text, "int MiniRtcSetDiagnosticDirectory(", "namespace {\ntemplate <typename Operation>")


def peer_header(text):
    text = replace(text, '#include "datachannel_connection.h"\n', '#include "network_proxy.h"\n')
    text = replace(text, '#include "signaling_client.h"\n#include "announcement_sync.h"\n')
    text = span(text, "  int Init(PeerConnectionParams", "  int InitDirect(")
    text = span(text, "  int UpdateConnectionSettings(", "  int AddVideoStream(")
    text = span(text, "  void SetAnnouncementCacheDirectory(", "  bool IsTerminalConnectionStatus(",
                "\n private:\n  std::string diagnostic_directory_;\n  std::string ice_path_cache_directory_;\n")
    text = replace(text, ",\n      const SessionSignaling::Binding& binding = {});", ");")
    text = span(text, "  std::string cfg_signal_server_ip_;", "  std::shared_ptr<SystemClock>")
    text = span(text, "  std::shared_ptr<SignalingClient>", "  std::shared_ptr<SignalSender>")
    return replace(text, "  std::shared_ptr<AnnouncementSync> announcements_;\n")


def peer_impl(text):
    text = replace(text, '#include "INIReader.h"\n')
    text = span(text, "MiniRtcVideoContentType ParseVideoContentType(", "}  // namespace")
    text = span(text, "int PeerConnection::Init(", "int PeerConnection::AddVideoStream(")
    text = replace(text, "  if (signaling_) signaling_->Close();\n")
    text = span(text, "    if (signaling_) {", "  }\n  if (callbacks.video_updates")
    text = span(text, "  if (auto* sessions = Sessions())", "  if (observe) {")
    text = span(text, "  std::shared_ptr<ConnectionInterface> connection;\n  if (direct_",
                "  if (observe) {", """\
  auto connection = std::make_shared<MiniRtcConnection>(
      clock_, signal_sender_, info, media_stream_ids_, callbacks);

""")
    text = replace(text, ", const SessionSignaling::Binding& binding) {", """) {
  if (!direct_ || origin != ConnectionOrigin::Direct || !info.direct_policy.enabled() ||
      !info.enable_srtp || info.turn_mode != MiniRtcTurnDisabled)
    return nullptr;""")
    text = replace(text, "    if (binding) binding->Activate();\n")
    text = replace(text, "const bool notify = origin != ConnectionOrigin::Offer || Sessions()->FailPendingOffer();",
                   "const bool notify = true;")
    text = span(text, "  if (signaling_) signaling_->ClearSessions();", "  for (const auto& [id, connection]")
    text = span(text, "int PeerConnection::SendSignalMessage(", "int64_t PeerConnection::GetSystemTimeMicros()")
    text = span(text, "bool PeerConnection::BuildConnectionInfo(", "void PeerConnection::StartIceWorker()")
    return span(text, "    if (msg.type == IceWorkMsg::Offer && !direct_", "    std::lock_guard work_lock",
                "    if (!direct_) return;\n")


def native_connection(text):
    # Avoid advertising unsupported H.26x fallbacks. The transport negotiates
    # only a common payload. Audio, RTX, FEC and KCP stay in the native stack.
    return span(text, "  if (media_stream_ids_.data_only", "\n}\n\nMiniRtcConnection::~",
                "  video_payload_types_ = {rtp::AV1};\n  preferred_video_pt_ = rtp::AV1;")


def video_types(text):
    text = span(text, "#if defined(_MSC_VER)", "#ifdef __cplusplus", "#define MINIRTC_API\n\n")
    return replace(text, "} MiniRtcVideoFrame;", "  uint32_t epoch;\n} MiniRtcVideoFrame;")


def raw_header(text):
    text = replace(text, "  RawFrame() = default;", "  uint32_t epoch = 0;\n  RawFrame() = default;")
    return replace(text, "    result.SetCapturedTimestamp(CapturedTimestamp());",
                   "    result.epoch = epoch;\n    result.SetCapturedTimestamp(CapturedTimestamp());")


def video_transport(text):
    # The queue replaces raw pictures, may downscale, and can replay a still
    # picture. Keep the original tag on the picture through all three paths.
    text = replace(text, "    raw_frame.SetCapturedTimestamp(",
                   "    raw_frame.epoch = video_frame->epoch;\n    raw_frame.SetCapturedTimestamp(")
    text = replace(text, "        scaled_frame.SetCapturedTimestamp(frame.CapturedTimestamp());",
                   "        scaled_frame.epoch = frame.epoch;\n"
                   "        scaled_frame.SetCapturedTimestamp(frame.CapturedTimestamp());")
    return replace(text, "          minirtc_video_frame.captured_timestamp = decoded_frame->CapturedTimestamp();",
                   "          minirtc_video_frame.epoch = decoded_frame->epoch;\n"
                   "          minirtc_video_frame.captured_timestamp = decoded_frame->CapturedTimestamp();")


def encoder_header(text):
    text = span(text, "    // libaom accepts", "  }\n\n  int Encode",
                "    return {MINIRTC_MAX_WIDTH, MINIRTC_MAX_HEIGHT};\n")
    return span(text, "  uint8_t* encoded_frame_ =", "  std::atomic<bool> force_i_frame_",
                "  uint32_t encoded_epoch_ = 0;\n")


def encoder_impl(text):
    # The first *encoded* picture after resume must be independent, even if
    # the input queue coalesced several captures or dropped the initial one.
    text = '#include "frame_epoch.h"\n#include <climits>\n' + text
    text = replace(text, "  if (raw_frame.IsDetailRepeat() &&", """\
  const bool new_epoch = raw_frame.epoch != encoded_epoch_;
  if (raw_frame.epoch < encoded_epoch_ || (new_epoch && raw_frame.IsDetailRepeat()))
    return 0;
  if (raw_frame.IsDetailRepeat() &&""")
    text = replace(text, "  if (0 == seq_++ % key_frame_interval_ || force_key_frame) {",
                   "  if (0 == seq_++ % key_frame_interval_ || force_key_frame || new_epoch) {")
    # Allocate a single owning buffer for the picture and its epoch OBU.
    text = replace(text, "  delete[] encoded_frame_;\n  encoded_frame_ = nullptr;\n\n")
    text = span(text, "  if (!encoded_frame_) {", "  if (!frame_for_encode_ || raw_frame.Width()", """\
  size_t source_bytes = 0;
  if (!raw_frame.Buffer() ||
      !GetNv12FrameSize(raw_frame.Width(), raw_frame.Height(), &source_bytes) ||
      raw_frame.Size() < source_bytes)
    return -1;

""")
    text = replace(text, "  if (width == 0) return -1;",
                   "  if (width == 0 || config.max_frame_rate <= 0 || config.key_frame_interval <= 0) return -1;")
    text = replace(text, "  aom_av1_encoder_config_.g_threads = 8;",
                   "  aom_av1_encoder_config_.g_threads = NumberOfThreads(\n"
                   "      width, height, static_cast<int>(std::thread::hardware_concurrency()));")
    text = replace(text, "  // Set control parameters\n",
                   "  SET_ENCODER_PARAM_OR_RETURN_ERROR(AOME_SET_ENABLEAUTOALTREF, 0);\n"
                   "  SET_ENCODER_PARAM_OR_RETURN_ERROR(AV1E_SET_ROW_MT, 1);\n")
    # libaom only guarantees the packet pointer until the next aom_codec_*
    # call. Query QP before starting iteration over the just-encoded picture.
    text = span(text, "      int qp = -1;", "      if (on_encoded_image) {")
    text = replace(text, "  aom_codec_iter_t iter = nullptr;", """\
  int qp = -1;
  const bool has_qp = aom_codec_control(
      &aom_av1_encoder_ctx_, AOME_GET_LAST_QUANTIZER_64, &qp) == AOM_CODEC_OK;
  aom_codec_iter_t iter = nullptr;""")
    text = replace(text, "      memcpy(encoded_frame_, pkt->data.frame.buf, pkt->data.frame.sz);\n"
                         "      encoded_frame_size_ = pkt->data.frame.sz;",
                   "      if (!pkt->data.frame.buf || pkt->data.frame.sz > INT_MAX - frame_epoch::kSize ||\n"
                   "          pkt->data.frame.pts != timestamp_ ||\n"
                   "          (new_epoch && !(pkt->data.frame.flags & AOM_FRAME_IS_KEY))) return -1;\n"
                   "      const auto* data = static_cast<const uint8_t*>(pkt->data.frame.buf);")
    text = span(text, "        EncodedFrame encoded_frame(encoded_frame_,", "        encoded_frame.SetFrameType(", """\
        EncodedFrame encoded_frame(pkt->data.frame.sz + frame_epoch::kSize,
                                   raw_frame.Width(), raw_frame.Height());
        auto* dest = encoded_frame.MutableBuffer();
        if (!dest) return -1;
        std::memcpy(dest, data, pkt->data.frame.sz);
        frame_epoch::Write(dest + pkt->data.frame.sz, raw_frame.epoch);
""")
    text = replace(text, "        on_encoded_image(encoded_frame);",
                   "        if (on_encoded_image(encoded_frame) >= 0) encoded_epoch_ = raw_frame.epoch;")
    return replace(text, "fwrite(encoded_frame_, 1, encoded_frame_size_, file_av1_);",
                   "fwrite(data, 1, pkt->data.frame.sz, file_av1_);")


def decoder_header(text):
    return span(text, "  DecodedFrame* decoded_frame_", "};\n}  // namespace minirtc", """\
  aom_codec_ctx_t codec_{};
  bool initialized_ = false;
  uint32_t decoded_epoch_ = 0;
  DecodedFrame frame_;
""")


PATCHES = {
    "api/minirtc_types.h": video_types,
    "frame/raw_frame.h": raw_header,
    "frame/decoded_frame.h": lambda text: replace(
        text, "  DecodedFrame() = default;", "  uint32_t epoch = 0;\n  DecodedFrame() = default;"),
    "transport/ice_transport_controller.cpp": video_transport,
    "api/minirtc.h": public_api,
    "api/signaling.h": signaling_header,
    "rtc/minirtc_inner.cpp": inner_api,
    "rtc/minirtc_inner.h": lambda text: span(
        text, "#ifdef USE_LIBDATACHANNEL_CONNECTION", "using namespace", '#include "peer_connection.h"\n\n'),
    "rtc/signaling.cpp": lambda text: span(
        span(text, "namespace {", "int MiniRtcSetIceFailureCallback("), "int MiniRtcInitRegistration(", None),
    "rtc/address_api.cpp": lambda text: span(
        text, '#include "network_proxy.h"', "int MiniRtcNormalizeDirectAddress(", "#include <cstring>\n\n"),
    "pc/peer_connection.h": peer_header,
    "pc/peer_connection.cpp": peer_impl,
    "pc/minirtc_connection.cpp": native_connection,
    "media/video/encode/aom/aom_av1_encoder.h": encoder_header,
    "media/video/encode/aom/aom_av1_encoder.cpp": encoder_impl,
    "media/video/decode/aom/aom_av1_decoder.h": decoder_header,
}


def selected(name):
    # Native xmake translation units only. The RTP tree also contains
    # experimental .cc files with duplicate symbols. No vendor SDK samples.
    directory, leaf = name.rsplit("/", 1)
    if name in {
        "media/media_codec.h", "media/video/decode/aom/aom_av1_decoder.h",
        "media/video/decode/video_decoder_factory.h", "media/video/encode/video_encoder_factory.h",
        "media/video/encode/encoder_input_timing.h", "shared/sdr_color.h", "ws/signal_sender.h",
        "rtc/address_api.cpp", "rtc/minirtc_inner.cpp", "rtc/minirtc_inner.h",
        "rtc/signaling.cpp", "rtc/video_api.cpp",
    }:
        return True
    if not leaf.endswith((".cpp", ".h", ".cc")):
        return False
    if name.startswith("common/"):
        return name != "common/api/video/video_timing.cc"
    if directory == "frame":
        return leaf != "cv_pixel_buffer_frame.h"
    if directory in {"transport", "pc"}:
        return not leaf.startswith(("web_", "datachannel_"))
    if directory == "rtp/rtp_packet":
        return not leaf.endswith(".cc")
    return directory in {
        "api", "log", "fec", "statistics", "ringbuffer", "thread", "ice", "srtp",
        "rtp/rtp_packetizer", "rtcp", "rtcp/rtcp_packet", "rtcp/rtcp_sender", "rtcp/rtp_feedback",
        "qos", "transport/channel", "transport/paced_sender", "media/audio/encode",
        "media/audio/decode", "media/resolution_adapter", "media/video/assemble_frame",
        "media/video/encode/aom",
    }


def prepare(upstream, output, export=False):
    source = (upstream / "src").resolve(strict=True)
    output = output.resolve()
    if output == source or source in output.parents or output in source.parents:
        raise ValueError("Use an isolated build directory outside MiniRTC/src")
    files = {}
    for item in source.rglob("*"):
        name = item.relative_to(source).as_posix()
        if item.is_file() and "/" in name and selected(name):
            files[name] = item.read_bytes().replace(b"\r\n", b"\n")
    digest = hashlib.sha256()
    for name, data in sorted(files.items()):
        digest.update(name.encode() + b"\0" + hashlib.sha256(data).digest())
    if digest.hexdigest() != SOURCE_SHA256:
        raise ValueError(f"MiniRTC direct source subset does not match {COMMIT}: {digest.hexdigest()}")

    if export:
        # Copy only unmodified inputs and notices for the source package.
        if output.exists() and any(output.iterdir()):
            raise ValueError("Export to a new or empty directory")
        files = {"src/" + name: data for name, data in files.items()}
        for name in ("LICENSE", "THIRD_PARTY_NOTICES.md", "thirdparty/webrtc/LICENSE",
                     "thirdparty/webrtc/PATENTS"):
            files[name] = (upstream / name).read_bytes().replace(b"\r\n", b"\n")
    else:
        for name, transform in PATCHES.items():
            files[name] = (NOTICE + transform(files[name].decode("utf-8"))).encode("utf-8")

    # Preserve timestamps of unchanged files for incremental Ninja builds.
    for name, data in files.items():
        target = output / name
        if target.exists() and target.read_bytes() == data:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    if not export:
        print(";".join(name for name in sorted(files) if name.endswith((".cpp", ".cc"))))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("upstream", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--export", action="store_true", help="Export unmodified build inputs and notices")
    args = parser.parse_args()
    prepare(args.upstream, args.output, args.export)
