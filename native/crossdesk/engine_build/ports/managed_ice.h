// SPDX-License-Identifier: LGPL-3.0-only
// Managed ICE for MiniRTC's authenticated, application-owned signaling API.
#pragma once

#include "direct_ice_policy.h"
#include "ice_server_config.h"

#include <algorithm>
#include <charconv>
#include <cstdint>
#include <cstring>
#include <optional>
#include <sstream>
#include <string>
#include <utility>

namespace minirtc::managed_ice {

// Only the application selects the local interface. Neither the peer nor
// a candidate may provide a host name or cause a DNS lookup.
using IPv4 = asio::ip::address_v4;

inline bool IsPrivate(const IPv4& ip) {
  const auto b = ip.to_bytes();
  return b[0] == 10 || (b[0] == 172 && b[1] >= 16 && b[1] <= 31) ||
         (b[0] == 192 && b[1] == 168);
}

inline std::optional<IPv4> Unicast(const std::string& text) {
  if (text.size() < 7 || text.size() > 15 ||
      text.find_first_not_of("0123456789.") != std::string::npos)
    return std::nullopt;
  const auto address = ParseDirectAddress(text);
  if (!address || !address->is_v4()) return std::nullopt;
  const auto ip = address->to_v4();
  const auto b = ip.to_bytes();
  // ParseDirectAddress excludes 0/8, loopback, multicast and class E.
  // Exclude shared, link-local, documentation and benchmarking networks.
  if ((b[0] == 100 && b[1] >= 64 && b[1] <= 127) ||
      (b[0] == 169 && b[1] == 254) ||
      (b[0] == 192 && b[1] == 0 && (b[2] == 0 || b[2] == 2)) ||
      (b[0] == 192 && b[1] == 88 && b[2] == 99) ||
      (b[0] == 198 && (b[1] == 18 || b[1] == 19)) ||
      (b[0] == 198 && b[1] == 51 && b[2] == 100) ||
      (b[0] == 203 && b[1] == 0 && b[2] == 113))
    return std::nullopt;
  return ip;
}

inline bool Public(const std::string& text) {
  const auto ip = Unicast(text);
  return ip && !IsPrivate(*ip);
}

// Credentials come from the authenticated Jarvis grant, never from SDP.
// Require one numeric service endpoint and the exact active session ID.
// A server behind one-to-one NAT may use its own private interface to
// reach its local TURN daemon. Other peers see only the public relay IP.
inline bool ReadGrant(const MiniRtcDirectOptions& options, MiniRtcTurnMode mode,
                      DirectIcePolicy& policy, IceServerConfiguration& config) {
  if ((mode != MiniRtcTurnAutoUdpTcp && mode != MiniRtcTurnForceUdpTcp) ||
      !options.managed_ice_json || !options.local_address ||
      !options.remote_address || !options.session_id ||
      std::strlen(options.managed_ice_json) > 8192)
    return false;
  const auto grant = nlohmann::json::parse(options.managed_ice_json, nullptr, false);
  if (!grant.is_object() || !grant.contains("relay_address") ||
      !grant["relay_address"].is_string() ||
      (grant.contains("allow_lan") && !grant["allow_lan"].is_boolean()) ||
      (grant.contains("local_public_address") && !grant["local_public_address"].is_string()) ||
      !ParseIceServerConfiguration(grant, config) || config.id != options.session_id)
    return false;

  policy.mode = IcePolicy::ManagedServers;
  policy.local_address = options.local_address;
  policy.remote_address = options.remote_address;
  policy.local_public_address = grant.value("local_public_address", std::string{});
  policy.relay_address = grant["relay_address"].get<std::string>();
  policy.allow_lan = grant.value("allow_lan", false);
  const auto local = Unicast(policy.local_address);
  if (!local || !Public(policy.remote_address) || !Public(policy.relay_address) ||
      (grant.contains("local_public_address") && !Public(policy.local_public_address)) ||
      (!IsPrivate(*local) && !policy.local_public_address.empty() &&
       policy.local_public_address != policy.local_address) ||
      (policy.allow_lan && policy.local_public_address != policy.remote_address))
    return false;

  if (config.servers.empty() || config.expires_at - IceUnixTime() > 3900)
    return false;
  const auto& host = config.servers.front().host;
  if (host != policy.relay_address &&
      !(IsPrivate(*local) && host == policy.local_address &&
        (policy.local_public_address.empty() || policy.local_public_address == policy.relay_address)))
    return false;

  bool has_stun = false, has_udp = false, has_tcp = false;
  for (const auto& server : config.servers) {
    if (server.host != host || server.port != 3478 || server.tls) return false;
    if (!server.turn) has_stun = true;
    else if (server.expires_at != config.expires_at) return false;
    else if (server.tcp) has_tcp = true;
    else has_udp = true;
  }
  return has_stun && has_udp && has_tcp;
}

// Both sides send the description before gathering. Enforce trickle-only
// addressing so the SDP parser cannot admit a second set of destinations
// outside the candidate checks below. Media sections share one ICE ufrag.
inline bool Description(const std::string& sdp, std::string* ufrag = nullptr) {
  if (sdp.empty() || sdp.size() > 128 * 1024 || sdp.find('\0') != std::string::npos)
    return false;
  std::istringstream lines(sdp);
  std::string line, fragment;
  while (std::getline(lines, line)) {
    if (!line.empty() && line.back() == '\r') line.pop_back();
    if (line.find('\r') != std::string::npos ||
        line.rfind("a=candidate:", 0) == 0 || line.rfind("a=remote-candidates:", 0) == 0 ||
        (line.rfind("c=", 0) == 0 && line != "c=IN IP4 0.0.0.0"))
      return false;
    if (line.rfind("a=ice-ufrag:", 0) == 0) {
      const auto value = line.substr(12);
      if (value.empty() || value.size() > 256 ||
          !std::all_of(value.begin(), value.end(),
                       [](unsigned char c) { return c >= '!' && c <= '~'; }) ||
          (!fragment.empty() && fragment != value))
        return false;
      fragment = value;
    }
  }
  const auto fingerprints = SplitIceFingerprint(sdp);
  if (fragment.empty() || !fingerprints || fingerprints->fingerprint.empty() ||
      !SupportsUniqueIceAttribute(sdp, "a=x-minirtc-srtp-key-layout:", kSrtpKeyLayoutAttribute) ||
      !ParseAudioDataSrtpCapability(sdp).value_or(false))
    return false;
  if (ufrag) *ufrag = std::move(fragment);
  return true;
}

template <typename T>
inline bool Number(const std::string& field, T& value) {
  const auto end = field.data() + field.size();
  const auto parsed = std::from_chars(field.data(), end, value);
  return parsed.ec == std::errc() && parsed.ptr == end && value;
}

// Malformed signals fail the session. A valid but unusable mapped address
// is just skipped so a different NAT mapping cannot suppress TURN fallback.
// libnice emits raddr/rport for mapped candidates. Never forward the base
// address, which can disclose an unrelated interface or private subnet.
inline std::optional<std::string> Candidate(const std::string& input,
                                             const DirectIcePolicy& policy,
                                             MiniRtcTurnMode mode, bool local) {
  if (input.size() > 2048 || input.find_first_of("\r\n\0", 0, 3) != std::string::npos)
    return std::nullopt;
  std::istringstream fields(input);
  std::string foundation, component, transport, rank, address, port, typ, kind, extra;
  uint32_t priority;
  uint16_t service;
  if (!(fields >> foundation >> component >> transport >> rank >> address >> port >> typ >> kind) ||
      foundation.rfind("a=candidate:", 0) != 0 || foundation.size() <= 12 ||
      foundation.size() > 44 || foundation.find_first_not_of(
          "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz+/-_", 12) != std::string::npos ||
      component != "1" || transport != "UDP" || typ != "typ" ||
      !Number(rank, priority) || !Number(port, service) ||
      (kind != "host" && kind != "srflx" && kind != "relay"))
    return std::nullopt;
  if (fields >> extra) {
    std::string base, tag, base_port;
    uint16_t ignored;
    if (!local || extra != "raddr" || !(fields >> base >> tag >> base_port) ||
        tag != "rport" || !Number(base_port, ignored) || fields >> extra)
      return std::nullopt;
  }
  const auto ip = Unicast(address);
  if (!ip) return std::string{};
  if (kind == "relay") {
    if (address != policy.relay_address || service < 49160 || service > 49259)
      return std::string{};
  } else {
    if (MiniRtcIsRelayOnly(mode) || (local && kind == "host" && address != policy.local_address))
      return std::string{};
    if (IsPrivate(*ip)) {
      const auto own = Unicast(policy.local_address);
      if (!policy.allow_lan || kind != "host" || !own || !IsPrivate(*own) ||
          (ip->to_uint() >> 8) != (own->to_uint() >> 8) || (!local && *ip == *own) ||
          ip->to_bytes()[3] == 0 || ip->to_bytes()[3] == 255)
        return std::string{};
    } else {
      const auto& expected = local ? policy.local_public_address : policy.remote_address;
      if (!expected.empty() && address != expected) return std::string{};
    }
  }
  auto normalized = foundation + " 1 UDP " + std::to_string(priority) + " " + address + " " +
                    std::to_string(service) + " typ " + kind;
  if (!local && normalized != input) return std::nullopt;
  return normalized;
}

}  // namespace minirtc::managed_ice
