import QtQuick

// Crisp geometric "T3" vector monogram inspired by T3 Code's mark.
Item {
  id: root
  property real iconSize: 15
  property color color: "#ffffff"
  property color accentColor: color
  property bool highlightAccent: false

  implicitWidth: Math.round(iconSize * 1.15)
  implicitHeight: Math.round(iconSize)

  onColorChanged: canvas.requestPaint()
  onAccentColorChanged: canvas.requestPaint()
  onHighlightAccentChanged: canvas.requestPaint()
  onWidthChanged: canvas.requestPaint()
  onHeightChanged: canvas.requestPaint()

  Canvas {
    id: canvas
    anchors.fill: parent
    antialiasing: true

    onPaint: {
      var ctx = getContext("2d")
      ctx.reset()
      var w = width
      var h = height
      if (w <= 0 || h <= 0) return

      var stroke = Math.max(1.6, h * 0.145)
      ctx.lineCap = "round"
      ctx.lineJoin = "round"
      ctx.lineWidth = stroke

      // "T" on the left half
      var topY = h * 0.18
      var botY = h * 0.82
      var tLeft = w * 0.08
      var tRight = w * 0.50
      var tMid = (tLeft + tRight) * 0.5

      ctx.strokeStyle = root.color
      ctx.beginPath()
      ctx.moveTo(tLeft, topY)
      ctx.lineTo(tRight, topY)
      ctx.moveTo(tMid, topY)
      ctx.lineTo(tMid, botY)
      ctx.stroke()

      // Geometric "3" on the right half (optionally accented in T3 violet/phase tone)
      var xL = w * 0.57
      var xR = w * 0.90
      var midY = h * 0.50
      var r = (botY - topY) * 0.25

      ctx.strokeStyle = root.highlightAccent ? root.accentColor : root.color
      ctx.beginPath()
      ctx.moveTo(xL, topY)
      ctx.lineTo(xR - r * 0.35, topY)
      ctx.quadraticCurveTo(xR + stroke * 0.15, topY, xR + stroke * 0.15, topY + r)
      ctx.quadraticCurveTo(xR + stroke * 0.15, midY, xR - r * 0.45, midY)
      ctx.lineTo(xL + (xR - xL) * 0.22, midY)
      ctx.moveTo(xR - r * 0.45, midY)
      ctx.quadraticCurveTo(xR + stroke * 0.2, midY, xR + stroke * 0.2, botY - r)
      ctx.quadraticCurveTo(xR + stroke * 0.2, botY, xR - r * 0.35, botY)
      ctx.lineTo(xL, botY)
      ctx.stroke()
    }
  }
}
