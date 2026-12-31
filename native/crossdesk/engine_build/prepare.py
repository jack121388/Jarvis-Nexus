# SPDX-License-Identifier: LGPL-3.0-only
"""Stage pinned MiniRTC sources with Jarvis signaling and managed ICE."""
import argparse
import hashlib
from pathlib import Path


COMMIT = "1bd859b1b92b029b4793e07f1be7a4e4f772ea0e"
SOURCE_SHA256 = "a15fab89b492f43d375face4d7ef6a18f12fc9ccfd18b4ea3cc70e8fd7783d1d"
NOTICE = "// Modified for Jarvis managed ICE and AV1, 2026-12-31.\n"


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
 * Managed ICE static build. Select MiniRtcVideoCodecAV1, register outgoing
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
    text = replace(text, "// IP direct sessions", "// Managed ICE with authenticated application signaling")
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
  if (!direct_ || origin != ConnectionOrigin::Direct || info.direct_policy.enabled() ||
      !info.enable_srtp || !ConnectionIceConfigFresh(info) ||
      (info.turn_mode != MiniRtcTurnAutoUdpTcp && info.turn_mode != MiniRtcTurnForceUdpTcp))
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
    text = span(text, "  if (media_stream_ids_.data_only", "\n}\n\nMiniRtcConnection::~",
                "  video_payload_types_ = {rtp::AV1};\n  preferred_video_pt_ = rtp::AV1;")
    # Managed ICE can select a route before DTLS completes. Only the
    # secure-ready notification may release application data or frames.
    text = replace(text, 'if (info_.direct_policy.enabled() && ice_status == "ready")',
                   'if (ice_status == "ready")')
    text = replace(text, '"ready" == ice_status || "secure_ready" == ice_status',
                   '"secure_ready" == ice_status')
    return replace(text, "else if (info_.direct_policy.enabled())", "else")


def managed_peer(text):
    # Keep the authenticated callback API. Use upstream's managed agent
    # with a per-session server configuration instead of a cloud login.
    text = replace(text, '#include "peer_connection.h"',
                   '#include "peer_connection.h"\n#include "managed_ice.h"')
    text = replace(text, "options.version != 1", "options.version != 2 || !params.enable_srtp")
    text = replace(text, "  direct_ = true;", """\
  DirectIcePolicy policy;
  IceServerConfiguration servers;
  if (!managed_ice::ReadGrant(options, params.turn_mode, policy, servers)) return -1;
  direct_ = true;""")
    text = span(text, "  connection_info_.direct_policy =", "  connection_info_.direct_error =", """\
  connection_info_.direct_policy = std::move(policy);
  connection_info_.ice_config = std::move(servers);
""")
    text = replace(text, "connection_info_.turn_mode = MiniRtcTurnDisabled;",
                   "connection_info_.turn_mode = params.turn_mode;")
    text = span(text, "    if (!PrepareDirectSdp(", "        (!direct_remote_ufrag_", """\
    if (!managed_ice::Description(msg.remote_sdp, &remote_ufrag) ||
""")
    return span(text, "      auto normalized = NormalizeDirectCandidate(",
                "      if (!direct_candidates_.insert", """\
      auto normalized = managed_ice::Candidate(j["candidate"].get_ref<const std::string&>(),
          connection_info_.direct_policy, connection_info_.turn_mode, false);
      if (!normalized) return fail();
      if (normalized->empty()) return 0;
""")


def managed_agent(text):
    # Never enumerate network adapters or map router ports. libnice
    # gathers on the single interface already selected by the application.
    text = span(text, "struct UdpPortRange {", "bool AddTurnRelay(")
    text = span(text, "  if (!direct_policy_.enabled() && !ice_config_.Fresh())",
                "  if (nice_thread_.joinable()", """\
  if (direct_policy_.enabled() || !ice_config_.Fresh() || !enable_srtp_ ||
      use_reliable_ice_ || !use_trickle_ice_ ||
      (turn_mode_ != MiniRtcTurnAutoUdpTcp && turn_mode_ != MiniRtcTurnForceUdpTcp))
    return -1;
""")
    text = span(text, "  std::optional<UdpPortRange> host_udp_ports;", "  {\n    std::lock_guard<std::mutex> lk(init_mutex_);")
    text = replace(text, "[this, host_udp_ports]()", "[this]()")
    text = span(text, "    if (direct_policy_.enabled()) {\n      const bool supports_policy",
                "        g_object_unref(agent);", """\
    {
      NiceAddress local{};
      if (!nice_address_set_from_string(&local, direct_policy_.local_address.c_str()) ||
          nice_address_ip_version(&local) != 4 || !nice_agent_add_local_address(agent, &local)) {
""")
    text = span(text, '      g_object_set(agent, "ice-udp",', '    g_object_set(agent, "max-connectivity-checks"', """\
      // UDP candidates include allocations obtained over TURN/TCP. No
      // unrequested TCP listener or UPnP mapping on the local network.
      g_object_set(agent, "ice-udp", TRUE, "ice-tcp", FALSE, "upnp", FALSE, nullptr);
    }

""")
    text = span(text, '#if defined(MINIRTC_IOS) || defined(__ANDROID__)\n    // Mobile libnice',
                '    g_signal_connect(agent, "candidate-gathering-done",')
    text = span(text, "    if (host_udp_ports) {", "    if (has_video_stream_) {")
    # Keep the relay-to-P2P upgrade window, but do not advertise or run
    # speculative port prediction. Only authenticated ICE pairs are needed.
    text = span(text, '    if (g_object_class_find_property(G_OBJECT_GET_CLASS(agent_.load()),\n'
                '                                     "stun-servers") != nullptr) {',
                "  return local_sdp_;", "  }\n")
    text = span(text, "  p2p_enhancement_enabled_.store(\n", "  if (has_upgrade_extension) {")
    text = span(text, "  // Only the standard media fingerprint", "  // Both peers must agree", """\
  if (fingerprints->fingerprint.empty() || !standard_srtp_key_layout) return -1;
""")
    text = replace(text, "if (direct_policy_.enabled() && direct_error_) direct_error_(error);",
                   "if (direct_error_) direct_error_(error);")
    return replace(text, "if (direct_policy_.enabled() && direct_error_)\n", "if (direct_error_)\n")


def managed_transport(text):
    text = replace(text, '#include "ice_transport.h"',
                   '#include "ice_transport.h"\n#include "managed_ice.h"')
    text = span(text, "  if (!use_trickle_ice_ || !cand) return;",
                "  std::lock_guard<std::mutex> lock(local_candidate_mutex_);", """\
  if (!use_trickle_ice_ || !cand || cand->transport != NICE_CANDIDATE_TRANSPORT_UDP ||
      cand->component_id != NICE_COMPONENT_TYPE_RTP || nice_address_ip_version(&cand->addr) != 4)
    return;
""")
    text = span(text, "  const std::string candidate_sdp(sdp);",
                "\n}\n\nvoid IceTransport::SendLocalCandidateLocked", """\
  auto candidate = managed_ice::Candidate(sdp, direct_policy_, turn_mode_, true);
  g_free(sdp);
  if (!candidate || candidate->empty() || !seen_local_candidate_sdps_.insert(*candidate).second)
    return;
  SendLocalCandidateLocked(*candidate);""")
    for role in ("offer", "answer"):
        # Both branches have identical validation immediately after SDP assembly.
        start = text.index("int IceTransport::Send" + role.title() + "() {")
        text = text[:start] + span(text[start:], "  if (direct_policy_.enabled() &&",
                                   "    if (direct_error_)", """\
  if (!managed_ice::Description(local_sdp_)) {
""")
    text = replace(text, "if (direct_policy_.enabled() && (!enable_srtp || !audio_data_srtp))",
                   "if (!enable_srtp || !audio_data_srtp)")
    return span(text, "  if (enable_srtp_ && !audio_data_srtp_enabled_) {", "  return true;\n}")


def video_types(text):
    text = span(text, "#if defined(_MSC_VER)", "#ifdef __cplusplus", "#define MINIRTC_API\n\n")
    text = span(text, " * @brief Configuration for an authenticated IP direct session.",
                " * send_signal receives", """\
 * @brief Jarvis peer configuration for one authenticated signaling session.
 *
 * The caller supplies its server-issued ICE configuration and peer identity.
 * Select MiniRtcTurnAutoUdpTcp or MiniRtcTurnForceUdpTcp and enable SRTP.
 * All option strings are borrowed until MiniRtcInitDirectPeer returns.
""")
    text = span(text, "  /// Must be 1.\n  uint32_t version;\n  const char* local_id;",
                "  bool offerer;", """\
  /// Managed ICE ABI 2.
  uint32_t version;
  const char* local_id;
  const char* remote_id;
  const char* session_id;
  /// IPv4 interface selected by the local application for this session.
  const char* local_address;
  /// Public IPv4 of the peer observed by the authenticated service.
  const char* remote_address;
  /// ICE v1 JSON with id=session_id, relay_address, and a STUN plus
  /// TURN/UDP and TURN/TCP grant on port 3478. The optional allow_lan
  /// requires local_public_address == remote_address. Keep this private.
  const char* managed_ice_json;
""")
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
    "pc/direct_peer.cpp": managed_peer,
    "ice/direct_ice_policy.h": lambda text: replace(
        text, "  std::string remote_address;",
        "  std::string remote_address, local_public_address, relay_address;\n  bool allow_lan = false;"),
    # The upstream pool-wide probe sends packets outside negotiated ICE pairs.
    "ice/ice_agent.h": lambda text: replace(
        text, "const PunchConfig punch_config_ = ProcessPunchConfig();", "const PunchConfig punch_config_{};"),
    "ice/ice_agent.cpp": managed_agent,
    "transport/ice_transport.cpp": managed_transport,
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
