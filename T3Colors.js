.pragma library

// T3 Code's vivid phase palette (dark-theme and light-theme tuned),
// matching T3 Code's sidebar and mobile live status semantics.
function isLightColor(c) {
  if (!c) return false
  var r = Number(c.r || 0)
  var g = Number(c.g || 0)
  var b = Number(c.b || 0)
  var lum = 0.2126 * r + 0.7152 * g + 0.0722 * b
  return lum > 0.55
}

function phaseHex(phase, lightBg, mode, accentColor, urgentColor, mutedColor) {
  if (mode === "Theme") {
    if (phase === "approval" || phase === "input" || phase === "failed") return urgentColor
    if (phase === "working" || phase === "ready") return accentColor
    return mutedColor
  }
  if (lightBg) {
    switch (phase) {
      case "approval": return "#D97706" // amber-600
      case "input":    return "#9333EA" // purple-600 (T3 violet)
      case "failed":   return "#DC2626" // red-600
      case "working":  return "#0284C7" // sky-600
      case "ready":    return "#16A34A" // green-600
      case "brand":    return "#9333EA" // T3 signature violet
      default:         return mutedColor
    }
  }
  switch (phase) {
    case "approval": return "#FBBF24" // amber-400
    case "input":    return "#C084FC" // purple-400 (T3 violet)
    case "failed":   return "#F87171" // red-400
    case "working":  return "#38BDF8" // sky-400
    case "ready":    return "#4ADE80" // green-400
    case "brand":    return "#C084FC" // T3 signature violet
    default:         return mutedColor
  }
}

function phaseTintAlpha(phase) {
  if (phase === "approval" || phase === "input" || phase === "failed") return 0.16
  if (phase === "working" || phase === "ready") return 0.12
  return 0.05
}
