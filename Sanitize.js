.pragma library

// Neutralizes markup and control characters before passing dynamic text to
// Omarchy-owned sinks (tooltips, notifications) whose internal Text format
// this plugin does not control.
function plain(value, maxLen) {
  var limit = (typeof maxLen === "number" && maxLen > 0) ? maxLen : 160
  var s = String(value === undefined || value === null ? "" : value)
  s = s.replace(/[\x00-\x1F\x7F]/g, " ")
  s = s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
  s = s.replace(/\s+/g, " ").trim()
  if (s.length > limit) s = s.slice(0, limit - 1) + "…"
  return s
}

function isSafeId(value) {
  var s = String(value || "")
  if (s.length === 0 || s.length > 200) return false
  return /^[A-Za-z0-9._:@/-]+$/.test(s)
}

function isSafeHttpsUrl(value) {
  var s = String(value || "")
  if (s.length === 0 || s.length > 256) return false
  return /^https:\/\/[A-Za-z0-9.-]+(:[0-9]{1,5})?(\/[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]*)?$/.test(s)
}

function isSafeLocalUrl(value) {
  var s = String(value || "")
  if (s.length === 0 || s.length > 128) return false
  return /^http:\/\/127\.0\.0\.1:[0-9]{2,5}(\/[A-Za-z0-9._\/-]*)?$/.test(s)
}

function relativeAge(isoString, nowMs) {
  if (!isoString) return ""
  var ts = Date.parse(String(isoString))
  if (isNaN(ts)) return ""
  var ref = typeof nowMs === "number" ? nowMs : Date.now()
  var sec = Math.max(0, Math.floor((ref - ts) / 1000))
  if (sec < 60) return "now"
  var min = Math.floor(sec / 60)
  if (min < 60) return min + "m"
  var hr = Math.floor(min / 60)
  if (hr < 24) return hr + "h"
  var day = Math.floor(hr / 24)
  return day + "d"
}
