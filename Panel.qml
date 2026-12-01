import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui
import "Sanitize.js" as Sanitize
import "T3Colors.js" as T3Colors

Panel {
  id: root
  moduleName: "poitee.t3code"
  ipcTarget: "poitee.t3code"

  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight

  // Preview override so `omarchy agent look plugin --set` can inspect any state cleanly
  property bool demoMode: false

  // Live T3 Code & fleet state
  property bool serverRunning: false
  property int serverPort: 3773
  property string serverVersion: ""
  property string serverUptime: ""
  property string localEnvId: ""
  property bool windowOpen: false
  property bool windowFocused: false
  property string windowTitle: ""
  property string windowWorkspace: ""
  property bool telemetryEnabled: true
  property bool telemetryNeedsRestart: false
  property var knownPhases: ({})
  property bool phasesInitialized: false
  property int bgTickCount: 0
  property int liveTickCount: 0
  property double lastWalWatchMs: 0

  // Phase counts
  property int approvalCount: 0
  property int inputCount: 0
  property int failedCount: 0
  property int workingCount: 0
  property int readyCount: 0
  property int snoozedCount: 0
  property int settledCount: 0

  property var projects: []
  property var providers: []
  property var providerGroups: []
  property var threads: []
  property var environments: []
  property int reachableEnvs: 0
  property int totalEnvs: 0
  property bool fleetSynced: false
  property bool syncingFleet: false

  // Progressive disclosure & collapsible section states
  property bool searchOpen: false
  property string filterQuery: ""
  property string selectedMachine: "all"
  property bool expandNeedsYou: true
  property bool expandWorking: true
  property bool expandReady: true
  property bool showSnoozed: false
  property bool showSettled: false
  property bool showFleetDrawer: false

  // Keyboard navigation & inline interactions
  property int cursorIndex: -1
  property bool composerOpen: false
  property string composerDraft: ""
  property string selectedProjectId: ""
  property string selectedProviderId: ""
  property string selectedModelSlug: ""
  property bool newThreadWorktree: false
  property bool actionBusy: false
  property bool pendingFleetResync: false
  property int actionGen: 0
  property int syncStartedGen: 0
  property var optimisticOverrides: ({})
  property string replyThreadId: ""
  property string replyEnvId: ""
  property string replyDraft: ""
  property string snoozeThreadId: ""
  property string snoozeEnvId: ""
  property string peekThreadId: ""
  property string peekEnvId: ""
  property bool peekLoading: false
  property var peekMessages: []
  property string peekError: ""
  property string toastText: ""
  property bool toastIsError: false
  property double nowMs: Date.now()
  property double lastWatchMs: 0

  readonly property string colorMode: String(setting("colorMode", "T3"))
  readonly property bool syncFleetEnabled: setting("syncFleet", true) !== false
  readonly property bool notifyOnAttentionEnabled: setting("notifyOnAttention", true) !== false
  readonly property bool verticalBar: Boolean(bar && bar.vertical)
  readonly property bool lightSurface: T3Colors.isLightColor(Commons.Color.popups.background)
  readonly property bool lightBar: T3Colors.isLightColor(Commons.Color.background)
  readonly property bool editingActive: composerOpen || replyThreadId !== "" || snoozeThreadId !== "" || searchOpen
  readonly property string helperPath: String(Qt.resolvedUrl("t3_helper.py")).replace(/^file:\/\//, "")
  readonly property string t3HomeDir: {
    var envHome = String(Quickshell.env("T3CODE_HOME") || "").trim()
    return envHome !== "" ? envHome : (Quickshell.env("HOME") + "/.t3")
  }
  readonly property string runtimeJsonPath: t3HomeDir + "/userdata/server-runtime.json"
  readonly property string stateWalPath: t3HomeDir + "/userdata/statev2.sqlite-wal"

  readonly property int needsYouCount: approvalCount + inputCount + failedCount
  readonly property int inboxCount: needsYouCount + workingCount + readyCount
  readonly property int minBestAvailPercent: {
    var m = 101
    for (var i = 0; i < providerGroups.length; i++) {
      var p = Number(providerGroups[i].bestAvailPercent)
      if (p >= 0 && p < m) m = p
    }
    return m <= 100 ? m : -1
  }

  function availColor(pct) {
    if (pct <= 10) return phaseColor("failed", false)
    if (pct <= 25) return phaseColor("approval", false)
    return phaseColor("ready", false)
  }

  function formatGroupTooltip(grp) {
    if (!grp) return ""
    var accts = (grp.accounts && grp.accounts.length > 0) ? grp.accounts : []
    var lines = []
    for (var i = 0; i < accts.length; i++) {
      var a = accts[i]
      if (!a) continue
      var prefix = accts.length > 1 ? (String(a.label || ("#" + (i + 1))) + ": ") : ""
      var hostNote = ""
      var mList = (a.machines && a.machines.length > 0) ? a.machines : []
      var mCount = Number(a.machineCount || mList.length)
      if (accts.length > 1 && mList.length > 0) {
        var shown = []
        for (var j = 0; j < Math.min(3, mList.length); j++) shown.push(String(mList[j]))
        hostNote = " [" + shown.join(", ") + (mCount > 3 ? (" +" + (mCount - 3)) : "") + "]"
      } else if (mCount > 1) {
        hostNote = strings.t("quota.sharedHosts").arg(Commons.I18n.formatNumber(mCount))
      }
      var line = prefix
        + strings.t("quota.availEntry")
            .arg(Commons.I18n.formatNumber(Number(a.availPercent || 0)))
            .arg(String(a.windowLabel || "Quota"))
        + (a.resetsIn ? strings.t("quota.resetsIn").arg(String(a.resetsIn)) : "")
        + hostNote
      lines.push(line)
    }
    var header = accts.length > 1
      ? strings.t("quota.multiHeader").arg(String(grp.label || "")).arg(Commons.I18n.formatNumber(accts.length))
      : String(grp.label || "")
    return header + " — " + lines.join(" | ")
  }

  function prPillColor(threadObj, fallbackColor) {
    if (!threadObj) return fallbackColor
    var st = String(threadObj.prState || "")
    var ch = String(threadObj.prChecks || "")
    if (st === "merged") return phaseColor("input", false)
    if (ch === "failing" || ch === "failed" || ch === "error") return phaseColor("failed", false)
    if (ch === "passing" || ch === "success") return phaseColor("ready", false)
    if (ch === "pending") return phaseColor("working", false)
    if (st === "closed" || Boolean(threadObj.prDraft)) return dimText
    return fallbackColor
  }

  readonly property color dimText: Qt.rgba(Commons.Color.popups.text.r, Commons.Color.popups.text.g, Commons.Color.popups.text.b, 0.78)
  readonly property color subtleText: Qt.rgba(Commons.Color.popups.text.r, Commons.Color.popups.text.g, Commons.Color.popups.text.b, 0.64)
  readonly property color cardFill: Qt.rgba(Commons.Color.foreground.r, Commons.Color.foreground.g, Commons.Color.foreground.b, 0.065)
  readonly property color softCardFill: Qt.rgba(Commons.Color.foreground.r, Commons.Color.foreground.g, Commons.Color.foreground.b, 0.04)

  function phaseColor(phase, onBar) {
    return T3Colors.phaseHex(
      phase,
      onBar ? root.lightBar : root.lightSurface,
      root.colorMode,
      Commons.Color.accent,
      Commons.Color.urgent,
      root.dimText
    )
  }

  function alphaColor(c, a) {
    var col = Qt.color(c)
    return Qt.rgba(col.r, col.g, col.b, a)
  }

  function phaseLabel(phase) {
    if (phase === "approval") return strings.t("phase.approval")
    if (phase === "input") return strings.t("phase.input")
    if (phase === "failed") return strings.t("phase.failed")
    if (phase === "working") return strings.t("phase.working")
    if (phase === "ready") return strings.t("phase.ready")
    if (phase === "snoozed") return strings.t("phase.snoozed")
    return strings.t("phase.settled")
  }

  readonly property var islandSegments: {
    var segs = []
    var activeKinds = (approvalCount > 0 ? 1 : 0) + (inputCount > 0 ? 1 : 0) +
      (failedCount > 0 ? 1 : 0) + (workingCount > 0 ? 1 : 0) + (readyCount > 0 ? 1 : 0)

    if (activeKinds === 0) return segs

    if (activeKinds === 1) {
      if (approvalCount > 0) {
        segs.push({
          phase: "approval",
          text: approvalCount === 1 ? strings.t("island.approvalOne") : strings.t("island.approvalMany").arg(Commons.I18n.formatNumber(approvalCount))
        })
      } else if (inputCount > 0) {
        segs.push({
          phase: "input",
          text: inputCount === 1 ? strings.t("island.inputOne") : strings.t("island.inputMany").arg(Commons.I18n.formatNumber(inputCount))
        })
      } else if (failedCount > 0) {
        segs.push({
          phase: "failed",
          text: failedCount === 1 ? strings.t("island.failedOne") : strings.t("island.failedMany").arg(Commons.I18n.formatNumber(failedCount))
        })
      } else if (workingCount > 0) {
        segs.push({
          phase: "working",
          text: workingCount === 1 ? strings.t("island.workingOne") : strings.t("island.workingMany").arg(Commons.I18n.formatNumber(workingCount))
        })
      } else if (readyCount > 0) {
        segs.push({
          phase: "ready",
          text: readyCount === 1 ? strings.t("island.readyOne") : strings.t("island.readyMany").arg(Commons.I18n.formatNumber(readyCount))
        })
      }
      return segs
    }

    if (approvalCount > 0) segs.push({ phase: "approval", text: Commons.I18n.formatNumber(approvalCount) })
    if (inputCount > 0) segs.push({ phase: "input", text: Commons.I18n.formatNumber(inputCount) })
    if (failedCount > 0) segs.push({ phase: "failed", text: Commons.I18n.formatNumber(failedCount) })
    if (workingCount > 0) segs.push({ phase: "working", text: Commons.I18n.formatNumber(workingCount) })
    if (readyCount > 0) segs.push({ phase: "ready", text: Commons.I18n.formatNumber(readyCount) })
    return segs
  }

  readonly property string barLeadPhase: {
    if (approvalCount > 0) return "approval"
    if (inputCount > 0) return "input"
    if (failedCount > 0) return "failed"
    if (workingCount > 0) return "working"
    if (readyCount > 0) return "ready"
    return "brand"
  }

  readonly property string barTooltip: {
    if (!serverRunning && inboxCount === 0) return Sanitize.plain(strings.t("tooltip.offline"), 180)
    if (inboxCount === 0) {
      return Sanitize.plain(
        strings.t("tooltip.inboxZero")
          .arg(Commons.I18n.formatNumber(reachableEnvs))
          .arg(Commons.I18n.formatNumber(totalEnvs)),
        180
      )
    }
    var parts = []
    if (approvalCount > 0) parts.push(Commons.I18n.formatNumber(approvalCount) + " " + strings.t("phase.approval").toLowerCase())
    if (inputCount > 0) parts.push(Commons.I18n.formatNumber(inputCount) + " " + strings.t("phase.input").toLowerCase())
    if (failedCount > 0) parts.push(Commons.I18n.formatNumber(failedCount) + " " + strings.t("phase.failed").toLowerCase())
    if (workingCount > 0) parts.push(Commons.I18n.formatNumber(workingCount) + " " + strings.t("phase.working").toLowerCase())
    if (readyCount > 0) parts.push(Commons.I18n.formatNumber(readyCount) + " " + strings.t("phase.ready").toLowerCase())
    return Sanitize.plain(strings.t("tooltip.summary").arg(parts.join(" • ")), 180)
  }

  function matchesFilter(t) {
    if (!t) return false
    if (selectedMachine === "local" && !t.isLocal) return false
    if (selectedMachine !== "all" && selectedMachine !== "local" && String(t.environmentId || "") !== selectedMachine) return false
    var q = String(filterQuery || "").trim().toLowerCase()
    if (q === "") return true
    var hay = (
      String(t.title || "") + " " +
      String(t.machine || "") + " " +
      String(t.projectTitle || "") + " " +
      String(t.branch || "") + " " +
      String(t.provider || "") + " " +
      String(t.model || "") + " " +
      (t.prNumber > 0 ? ("#" + String(t.prNumber)) : "")
    ).toLowerCase()
    return hay.indexOf(q) !== -1
  }

  readonly property var filteredThreads: {
    var out = []
    for (var i = 0; i < threads.length; i++) {
      if (matchesFilter(threads[i])) out.push(threads[i])
    }
    return out
  }

  readonly property var needsYouList: filteredThreads.filter(function(t) {
    return t.phase === "approval" || t.phase === "input" || t.phase === "failed"
  })
  readonly property var workingList: filteredThreads.filter(function(t) { return t.phase === "working" })
  readonly property var readyList: filteredThreads.filter(function(t) { return t.phase === "ready" })
  readonly property var snoozedList: filteredThreads.filter(function(t) { return t.phase === "snoozed" })
  readonly property var settledList: filteredThreads.filter(function(t) { return t.phase === "settled" })

  readonly property var visibleNavThreads: {
    var flat = []
    if (expandNeedsYou || filterQuery.trim() !== "") flat = flat.concat(needsYouList)
    if (expandWorking || filterQuery.trim() !== "") flat = flat.concat(workingList)
    if (expandReady || filterQuery.trim() !== "") flat = flat.concat(readyList)
    if (showSnoozed || filterQuery.trim() !== "") flat = flat.concat(snoozedList)
    if (showSettled || filterQuery.trim() !== "") flat = flat.concat(settledList)
    return flat
  }

  readonly property var cursorThread: (cursorIndex >= 0 && cursorIndex < visibleNavThreads.length)
    ? visibleNavThreads[cursorIndex]
    : null

  function isThreadSelected(threadObj) {
    if (!threadObj || !cursorThread) return false
    return String(threadObj.id) === String(cursorThread.id) &&
      String(threadObj.environmentId || "") === String(cursorThread.environmentId || "")
  }

  function moveCursor(delta) {
    var n = visibleNavThreads.length
    if (n === 0) {
      cursorIndex = -1
      return
    }
    if (cursorIndex < 0) {
      cursorIndex = delta > 0 ? 0 : n - 1
    } else {
      cursorIndex = Math.max(0, Math.min(n - 1, cursorIndex + delta))
    }
  }

  function showToast(msg, isError) {
    toastText = String(msg || "").slice(0, 140)
    toastIsError = Boolean(isError)
    toastTimer.restart()
  }

  function refreshStatus(syncFleet) {
    if (demoMode) return
    if (syncFleet && syncFleetEnabled) {
      if (syncProc.running) {
        pendingFleetResync = true
      } else {
        syncStartedGen = actionGen
        syncingFleet = true
        syncProc.running = true
      }
      return
    }
    if (!statusProc.running) statusProc.running = true
  }

  function applyOptimisticOverrides(list) {
    var overrides = root.optimisticOverrides || ({})
    var keys = Object.keys(overrides)
    if (keys.length === 0) return { threads: list, applied: false }
    var now = Date.now()
    var active = {}
    var activeCount = 0
    for (var k = 0; k < keys.length; k++) {
      var ov = overrides[keys[k]]
      if (ov && ov.untilMs > now) {
        active[keys[k]] = ov
        activeCount += 1
      }
    }
    if (activeCount !== keys.length) root.optimisticOverrides = active
    if (activeCount === 0) return { threads: list, applied: false }
    var out = []
    var applied = false
    for (var i = 0; i < list.length; i++) {
      var t = list[i]
      var key = t ? (String(t.environmentId || "") + "|" + String(t.id || "")) : ""
      var patch = key !== "" ? active[key] : null
      if (patch) {
        var copy = Object.assign({}, t)
        if (patch.phase !== undefined) copy.phase = patch.phase
        if (patch.pinned !== undefined) copy.pinned = patch.pinned
        if (patch.pendingApprovalId !== undefined) copy.pendingApprovalId = patch.pendingApprovalId
        if (patch.subagentCount !== undefined) copy.subagentCount = patch.subagentCount
        out.push(copy)
        applied = true
      } else {
        out.push(t)
      }
    }
    return { threads: out, applied: applied }
  }

  function applyStatus(raw, fromSync) {
    if (demoMode) return
    if (fromSync) syncingFleet = false
    var trimmed = String(raw || "").trim()
    if (trimmed === "") return
    try {
      var d = JSON.parse(trimmed)
      if (!d || typeof d !== "object") return
      if (d.server && typeof d.server === "object") {
        root.serverRunning = Boolean(d.server.running)
        root.serverPort = Math.max(1, Math.min(65535, Number(d.server.port) || 3773))
        root.serverVersion = String(d.server.version || "").slice(0, 32)
        root.serverUptime = String(d.server.uptime || "").slice(0, 24)
        root.localEnvId = Sanitize.isSafeId(d.server.environmentId) ? String(d.server.environmentId) : ""
      }
      if (d.window && typeof d.window === "object") {
        root.windowOpen = Boolean(d.window.open)
        root.windowFocused = Boolean(d.window.focused)
        root.windowTitle = String(d.window.title || "").slice(0, 100)
        root.windowWorkspace = String(d.window.workspace || "").slice(0, 16)
      }
      if (d.telemetry && typeof d.telemetry === "object") {
        root.telemetryEnabled = Boolean(d.telemetry.enabled)
        root.telemetryNeedsRestart = Boolean(d.telemetry.needsRestart)
      }
      if (fromSync && !root.actionBusy && root.syncStartedGen >= root.actionGen) {
        root.optimisticOverrides = ({})
      }
      root.projects = Array.isArray(d.projects) ? d.projects.slice(0, 8) : []
      root.providers = Array.isArray(d.providers) ? d.providers.slice(0, 8) : []
      root.providerGroups = Array.isArray(d.providerGroups) ? d.providerGroups.slice(0, 8) : []
      var incomingRaw = Array.isArray(d.threads) ? d.threads.slice(0, 40) : []
      var patched = root.applyOptimisticOverrides(incomingRaw)
      var incomingThreads = patched.threads
      root.checkAttentionNotifications(incomingThreads)
      if (!root.editingActive) {
        root.threads = incomingThreads
      }
      if (patched.applied || root.actionBusy) {
        recomputeCountsFromThreads(root.threads)
      } else if (d.counts && typeof d.counts === "object") {
        root.approvalCount = Math.max(0, Math.min(999, Number(d.counts.approval) || 0))
        root.inputCount = Math.max(0, Math.min(999, Number(d.counts.input) || 0))
        root.failedCount = Math.max(0, Math.min(999, Number(d.counts.failed) || 0))
        root.workingCount = Math.max(0, Math.min(999, Number(d.counts.working) || 0))
        root.readyCount = Math.max(0, Math.min(999, Number(d.counts.ready) || 0))
        root.snoozedCount = Math.max(0, Math.min(999, Number(d.counts.snoozed) || 0))
        root.settledCount = Math.max(0, Math.min(999, Number(d.counts.settled) || 0))
      }
      root.environments = Array.isArray(d.environments) ? d.environments.slice(0, 16) : []
      root.reachableEnvs = Math.max(0, Math.min(99, Number(d.reachableEnvs) || 0))
      root.totalEnvs = Math.max(0, Math.min(99, Number(d.totalEnvs) || 0))
      root.fleetSynced = Boolean(d.fleetSynced)
      root.nowMs = Date.now()
      if (root.selectedProjectId === "" && root.projects.length > 0) {
        root.selectedProjectId = String(root.projects[0].id || "")
      }
      if (root.cursorIndex >= root.visibleNavThreads.length) {
        root.cursorIndex = root.visibleNavThreads.length - 1
      }
    } catch (e) {}
  }

  function runHelperAction(args) {
    if (!Array.isArray(args) || args.length === 0 || actionProc.running) return false
    actionBusy = true
    actionProc.command = ["python3", helperPath].concat(args)
    actionProc.running = true
    return true
  }

  function handleActionResult(raw) {
    actionBusy = false
    var trimmed = String(raw || "").trim()
    if (trimmed === "") {
      root.optimisticOverrides = ({})
      refreshStatus(false)
      return
    }
    try {
      var d = JSON.parse(trimmed)
      if (!d || typeof d !== "object") return
      if (d.ok) {
        if (d.action === "send") {
          replyThreadId = ""
          replyEnvId = ""
          replyDraft = ""
          showToast(strings.t("toast.sent"), false)
          refreshStatus(true)
          return
        } else if (d.action === "resume") {
          showToast(strings.t("toast.resumed"), false)
          refreshStatus(true)
          return
        } else if (d.action === "settle") {
          snoozeThreadId = ""
          snoozeEnvId = ""
          showToast(strings.t("toast.settled"), false)
          refreshStatus(true)
          return
        } else if (d.action === "unsettle") {
          showToast(strings.t("toast.unsettled"), false)
          refreshStatus(true)
          return
        } else if (d.action === "snooze") {
          snoozeThreadId = ""
          snoozeEnvId = ""
          showToast(strings.t("toast.snoozed"), false)
          refreshStatus(true)
          return
        } else if (d.action === "wake" || d.action === "unsnooze") {
          showToast(strings.t("toast.woke"), false)
          refreshStatus(true)
          return
        } else if (d.action === "approve") {
          showToast(strings.t("toast.approved"), false)
          refreshStatus(true)
          return
        } else if (d.action === "decline") {
          showToast(strings.t("toast.declined"), false)
          refreshStatus(true)
          return
        } else if (d.action === "stop") {
          showToast(strings.t("toast.stopped"), false)
          refreshStatus(true)
          return
        } else if (d.action === "pin") {
          showToast(strings.t("toast.pinned"), false)
          refreshStatus(true)
          return
        } else if (d.action === "unpin") {
          showToast(strings.t("toast.unpinned"), false)
          refreshStatus(true)
          return
        } else if (d.action === "open-url") {
          if (opened) close()
          return
        } else if (d.action === "set-telemetry") {
          if (d.telemetry && typeof d.telemetry === "object") {
            root.telemetryEnabled = Boolean(d.telemetry.enabled)
            root.telemetryNeedsRestart = Boolean(d.telemetry.needsRestart)
          }
          showToast(root.telemetryEnabled ? strings.t("toast.telemetryOn") : strings.t("toast.telemetryOff"), false)
          return
        } else if (d.action === "start") {
          composerOpen = false
          composerDraft = ""
          showToast(strings.t("toast.started"), false)
          if (opened) close()
          refreshStatus(false)
          return
        } else if (d.action === "open-env" || d.action === "open-thread" || d.action === "open-draft" || d.action === "open-project") {
          if (opened) close()
          return
        }
      } else if (d.error) {
        root.optimisticOverrides = ({})
        console.warn("poitee.t3code action failed:", d.action || "", d.error)
        showToast(strings.t("toast.error").arg(String(d.error).slice(0, 100)), true)
      }
    } catch (e) {
      root.optimisticOverrides = ({})
      console.warn("poitee.t3code action parse error:", trimmed.slice(0, 160))
      showToast(strings.t("toast.error").arg(trimmed.slice(0, 100)), true)
    }
    refreshStatus(false)
  }

  function peekThread(threadId, envId) {
    if (!Sanitize.isSafeId(threadId)) return
    var targetEnv = Sanitize.isSafeId(envId) ? String(envId) : ""
    if (peekThreadId === threadId && peekEnvId === targetEnv) {
      peekThreadId = ""
      peekEnvId = ""
      peekMessages = []
      peekError = ""
      return
    }
    peekThreadId = threadId
    peekEnvId = targetEnv
    peekMessages = []
    peekError = ""
    peekLoading = true
    if (peekProc.running) peekProc.running = false
    peekProc.command = targetEnv !== ""
      ? ["python3", helperPath, "show", threadId, targetEnv]
      : ["python3", helperPath, "show", threadId]
    peekProc.running = true
  }

  function applyPeekResult(raw) {
    peekLoading = false
    var trimmed = String(raw || "").trim()
    if (trimmed === "") return
    try {
      var d = JSON.parse(trimmed)
      if (!d || typeof d !== "object") return
      if (d.ok) {
        peekMessages = Array.isArray(d.messages) ? d.messages.slice(0, 3) : []
        peekError = ""
      } else {
        peekMessages = []
        peekError = String(d.error || "Could not read thread").slice(0, 120)
      }
    } catch (e) {
      peekError = "Could not parse thread response"
    }
  }

  function sendThreadReply(threadId, text, envId) {
    var msg = String(text || "").trim()
    var targetEnv = Sanitize.isSafeId(envId) ? String(envId) : ""
    var isLocalTarget = targetEnv === "" || targetEnv === localEnvId
    if (isLocalTarget && !serverRunning) {
      showToast(strings.t("toast.offlineError"), true)
      return
    }
    if (!Sanitize.isSafeId(threadId) || msg === "") return
    var args = targetEnv !== ""
      ? ["send", threadId, msg.slice(0, 2000), targetEnv]
      : ["send", threadId, msg.slice(0, 2000)]
    runHelperAction(args)
  }

  function recomputeCountsFromThreads(list) {
    var c = { approval: 0, input: 0, failed: 0, working: 0, ready: 0, snoozed: 0, settled: 0 }
    for (var i = 0; i < list.length; i++) {
      var ph = String((list[i] && list[i].phase) || "settled")
      if (c[ph] !== undefined) c[ph] += 1
    }
    root.approvalCount = c.approval
    root.inputCount = c.input
    root.failedCount = c.failed
    root.workingCount = c.working
    root.readyCount = c.ready
    root.snoozedCount = c.snoozed
    root.settledCount = c.settled
  }

  function recordOptimisticOverride(threadId, envId, patch) {
    var next = Object.assign({}, root.optimisticOverrides || ({}))
    next[String(envId || "") + "|" + String(threadId)] = Object.assign({ untilMs: Date.now() + 30000 }, patch)
    root.optimisticOverrides = next
    root.actionGen = root.actionGen + 1
  }

  function optimisticUpdateThread(threadId, envId, patchFn) {
    var next = []
    var changed = false
    for (var i = 0; i < root.threads.length; i++) {
      var t = root.threads[i]
      if (t && String(t.id) === String(threadId) && String(t.environmentId || "") === String(envId || "")) {
        var copy = Object.assign({}, t)
        patchFn(copy)
        next.push(copy)
        changed = true
      } else {
        next.push(t)
      }
    }
    if (changed) {
      root.threads = next
      recomputeCountsFromThreads(next)
    }
  }

  function settleOrUnsettle(threadObj) {
    if (!threadObj || !Sanitize.isSafeId(threadObj.id) || actionProc.running) return
    var tid = String(threadObj.id)
    var act = String(threadObj.phase) === "settled" ? "unsettle" : "settle"
    var envId = Sanitize.isSafeId(threadObj.environmentId) ? String(threadObj.environmentId) : ""
    var nextPhase = (act === "settle") ? "settled" : "ready"
    if (!runHelperAction(envId !== "" ? [act, tid, envId] : [act, tid])) return
    recordOptimisticOverride(tid, envId, act === "settle" ? { phase: nextPhase, pinned: false } : { phase: nextPhase })
    optimisticUpdateThread(tid, envId, function(t) {
      t.phase = nextPhase
      if (act === "settle") t.pinned = false
    })
  }

  function snoozeThread(threadId, preset, envId) {
    if (!Sanitize.isSafeId(threadId) || actionProc.running) return
    var tid = String(threadId)
    var targetEnv = Sanitize.isSafeId(envId) ? String(envId) : ""
    var args = targetEnv !== ""
      ? ["snooze", tid, String(preset || "1h"), targetEnv]
      : ["snooze", tid, String(preset || "1h")]
    if (!runHelperAction(args)) return
    snoozeThreadId = ""
    snoozeEnvId = ""
    recordOptimisticOverride(tid, targetEnv, { phase: "snoozed" })
    optimisticUpdateThread(tid, targetEnv, function(t) { t.phase = "snoozed" })
  }

  function wakeThread(threadObj) {
    if (!threadObj || !Sanitize.isSafeId(threadObj.id) || actionProc.running) return
    var tid = String(threadObj.id)
    var envId = Sanitize.isSafeId(threadObj.environmentId) ? String(threadObj.environmentId) : ""
    if (!runHelperAction(envId !== "" ? ["wake", tid, envId] : ["wake", tid])) return
    recordOptimisticOverride(tid, envId, { phase: "ready" })
    optimisticUpdateThread(tid, envId, function(t) { t.phase = "ready" })
  }

  function resumeThread(threadObj) {
    if (!threadObj || !Sanitize.isSafeId(threadObj.id) || actionProc.running) return
    var tid = String(threadObj.id)
    var envId = Sanitize.isSafeId(threadObj.environmentId) ? String(threadObj.environmentId) : ""
    if (!runHelperAction(envId !== "" ? ["resume", tid, envId] : ["resume", tid])) return
    recordOptimisticOverride(tid, envId, { phase: "working" })
    optimisticUpdateThread(tid, envId, function(t) { t.phase = "working" })
  }

  function approveThread(threadObj) {
    if (!threadObj || !Sanitize.isSafeId(threadObj.id) || !Sanitize.isSafeId(threadObj.pendingApprovalId) || actionProc.running) return
    var tid = String(threadObj.id)
    var reqId = String(threadObj.pendingApprovalId)
    var envId = Sanitize.isSafeId(threadObj.environmentId) ? String(threadObj.environmentId) : ""
    var args = ["approve", tid, reqId]
    if (envId !== "") args.push(envId)
    if (!runHelperAction(args)) return
    recordOptimisticOverride(tid, envId, { phase: "working", pendingApprovalId: "" })
    optimisticUpdateThread(tid, envId, function(t) { t.phase = "working"; t.pendingApprovalId = "" })
  }

  function declineThread(threadObj) {
    if (!threadObj || !Sanitize.isSafeId(threadObj.id) || !Sanitize.isSafeId(threadObj.pendingApprovalId) || actionProc.running) return
    var tid = String(threadObj.id)
    var reqId = String(threadObj.pendingApprovalId)
    var envId = Sanitize.isSafeId(threadObj.environmentId) ? String(threadObj.environmentId) : ""
    var args = ["decline", tid, reqId]
    if (envId !== "") args.push(envId)
    if (!runHelperAction(args)) return
    recordOptimisticOverride(tid, envId, { phase: "working", pendingApprovalId: "" })
    optimisticUpdateThread(tid, envId, function(t) { t.phase = "working"; t.pendingApprovalId = "" })
  }

  function stopThread(threadObj) {
    if (!threadObj || !Sanitize.isSafeId(threadObj.id) || actionProc.running) return
    var tid = String(threadObj.id)
    var envId = Sanitize.isSafeId(threadObj.environmentId) ? String(threadObj.environmentId) : ""
    if (!runHelperAction(envId !== "" ? ["stop", tid, envId] : ["stop", tid])) return
    recordOptimisticOverride(tid, envId, { phase: "ready", subagentCount: 0 })
    optimisticUpdateThread(tid, envId, function(t) { t.phase = "ready"; t.subagentCount = 0 })
  }

  function pinOrUnpin(threadObj) {
    if (!threadObj || !Sanitize.isSafeId(threadObj.id) || actionProc.running) return
    var tid = String(threadObj.id)
    var act = Boolean(threadObj.pinned) ? "unpin" : "pin"
    var envId = Sanitize.isSafeId(threadObj.environmentId) ? String(threadObj.environmentId) : ""
    if (!runHelperAction(envId !== "" ? [act, tid, envId] : [act, tid])) return
    recordOptimisticOverride(tid, envId, { pinned: (act === "pin") })
    optimisticUpdateThread(tid, envId, function(t) { t.pinned = (act === "pin") })
  }

  function checkAttentionNotifications(threadList) {
    var nextMap = {}
    var alertThread = null
    for (var i = 0; i < threadList.length; i++) {
      var t = threadList[i]
      if (!t || !t.id) continue
      var key = String(t.environmentId || "local") + ":" + String(t.id)
      var ph = String(t.phase || "")
      nextMap[key] = ph
      if (root.phasesInitialized && !alertThread && (ph === "approval" || ph === "input" || ph === "failed")) {
        var prev = root.knownPhases[key]
        if (prev !== ph) {
          alertThread = t
        }
      }
    }
    root.knownPhases = nextMap
    if (!root.phasesInitialized) {
      root.phasesInitialized = true
      return
    }
    if (!alertThread || !root.notifyOnAttentionEnabled || root.windowFocused || root.opened || root.demoMode) return
    if (notifyProc.running) return
    var ph2 = String(alertThread.phase || "")
    var nTitle = ph2 === "approval"
      ? strings.t("notify.approvalTitle")
      : (ph2 === "input" ? strings.t("notify.inputTitle") : strings.t("notify.failedTitle"))
    var detail = ph2 === "approval"
      ? String(alertThread.pendingApprovalDetail || "")
      : (ph2 === "input" ? String(alertThread.pendingInputPrompt || "") : "")
    var nBody = String(alertThread.title || "T3 Code")
    if (alertThread.machine && !alertThread.isLocal) nBody += " (" + String(alertThread.machine) + ")"
    if (detail !== "") nBody += " — " + detail
    notifyProc.command = ["python3", helperPath, "notify", nTitle, nBody.slice(0, 180), ph2 === "failed" ? "critical" : "normal"]
    notifyProc.running = true
  }

  function openPrUrl(url) {
    var u = String(url || "").trim()
    if (!u.startsWith("https://") && !u.startsWith("http://")) return
    if (opened) close()
    runHelperAction(["open-url", u])
  }

  function toggleTelemetry() {
    var nextEnabled = !root.telemetryEnabled
    root.telemetryEnabled = nextEnabled
    runHelperAction(["telemetry", nextEnabled ? "on" : "off"])
  }

  function startNewThread(text) {
    var msg = String(text || "").trim()
    if (!serverRunning) {
      showToast(strings.t("toast.offlineError"), true)
      return
    }
    var pid = selectedProjectId !== "" ? selectedProjectId : (projects.length > 0 ? String(projects[0].id || "") : "")
    if (!Sanitize.isSafeId(pid) || msg === "") return
    var args = ["start", pid, msg.slice(0, 2000)]
    if (Sanitize.isSafeId(selectedProviderId) && Sanitize.isSafeId(selectedModelSlug)) {
      args.push("--provider", selectedProviderId, "--model", selectedModelSlug)
    }
    if (newThreadWorktree) {
      args.push("--worktree", "HEAD")
    }
    runHelperAction(args)
  }

  function openDraftInApp(text) {
    var msg = String(text || "").trim()
    if (opened) close()
    composerDraft = ""
    runHelperAction(["open-draft", msg.slice(0, 2000)])
  }

  function openThreadInApp(threadId, envId) {
    if (!Sanitize.isSafeId(threadId)) return
    if (opened) close()
    var targetEnv = Sanitize.isSafeId(envId) ? String(envId) : localEnvId
    var args = targetEnv !== "" ? ["open-thread", threadId, targetEnv] : ["open-thread", threadId]
    runHelperAction(args)
  }

  function openProjectInApp(projectId) {
    var pid = Sanitize.isSafeId(projectId)
      ? String(projectId)
      : (selectedProjectId !== "" ? selectedProjectId : (projects.length > 0 ? String(projects[0].id || "") : ""))
    if (opened) close()
    if (!Sanitize.isSafeId(pid)) {
      runHelperAction(["focus"])
      return
    }
    runHelperAction(["open-project", pid])
  }

  function openEnvInApp(envId) {
    if (!Sanitize.isSafeId(envId)) return
    if (opened) close()
    runHelperAction(["open-env", envId])
  }

  function focusOrLaunchApp() {
    if (opened) close()
    runHelperAction(["focus"])
  }

  function openPairQr() {
    if (opened) close()
    runHelperAction(["pair"])
  }

  Component.onCompleted: {
    if (!demoMode) refreshStatus(false)
  }

  onOpenedChanged: {
    if (opened) {
      cursorIndex = -1
      refreshStatus(false)
      if (syncFleetEnabled) refreshStatus(true)
      Qt.callLater(function() {
        if (panel.loadedContent) panel.loadedContent.forceActiveFocus()
      })
    } else {
      searchOpen = false
      filterQuery = ""
      composerOpen = false
      replyThreadId = ""
      replyEnvId = ""
      snoozeThreadId = ""
      snoozeEnvId = ""
      peekThreadId = ""
      peekEnvId = ""
      peekMessages = []
      peekError = ""
      cursorIndex = -1
    }
  }

  Commons.Translations {
    id: strings
    directory: Qt.resolvedUrl("i18n")
  }

  WatchedFile {
    id: runtimeWatcher
    path: root.runtimeJsonPath
    onTextChanged: {
      if (root.demoMode || root.opened) return
      var now = Date.now()
      if (now - root.lastWatchMs >= 4000) {
        root.lastWatchMs = now
        root.refreshStatus(false)
      }
    }
  }

  WatchedFile {
    id: walWatcher
    path: root.stateWalPath
    onTextChanged: {
      if (root.demoMode || root.opened) return
      var now = Date.now()
      if (now - root.lastWalWatchMs >= 4000) {
        root.lastWalWatchMs = now
        root.refreshStatus(false)
      }
    }
  }

  Process {
    id: notifyProc
    running: false
  }

  Process {
    id: statusProc
    running: false
    command: ["python3", root.helperPath, "status"]
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: root.applyStatus(text, false)
    }
  }

  Process {
    id: syncProc
    running: false
    command: ["python3", root.helperPath, "status", "--sync-fleet"]
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: root.applyStatus(text, true)
    }
    onExited: {
      root.syncingFleet = false
      if (root.pendingFleetResync) {
        root.pendingFleetResync = false
        root.refreshStatus(true)
      }
    }
  }

  Process {
    id: peekProc
    running: false
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: root.applyPeekResult(text)
    }
    onExited: root.peekLoading = false
  }

  Process {
    id: actionProc
    running: false
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: root.handleActionResult(text)
    }
    stderr: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        var err = String(text || "").trim()
        if (err !== "") {
          console.warn("poitee.t3code actionProc stderr:", err.slice(0, 200))
          if (root.toastText === "") {
            root.showToast(strings.t("toast.error").arg(err.slice(0, 100)), true)
          }
        }
      }
    }
    onExited: root.actionBusy = false
  }

  Timer {
    id: liveTimer
    interval: 3000
    repeat: true
    running: root.opened && !root.demoMode && !root.editingActive && !root.actionBusy
    onTriggered: {
      root.liveTickCount = root.liveTickCount + 1
      var doFleet = root.syncFleetEnabled && (root.liveTickCount % 4 === 0)
      root.refreshStatus(doFleet)
    }
  }

  // Keep bar island & attention alerts fresh while closed (local every 25s, fleet sync every 75s)
  Timer {
    id: backgroundTimer
    interval: 25000
    repeat: true
    running: !root.opened && !root.demoMode
    onTriggered: {
      root.bgTickCount = root.bgTickCount + 1
      var doFleet = root.syncFleetEnabled && (root.bgTickCount % 3 === 0)
      root.refreshStatus(doFleet)
    }
  }

  Timer {
    id: toastTimer
    interval: 4000
    repeat: false
    onTriggered: root.toastText = ""
  }

  // Bar island button
  WidgetButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    labelVisible: false
    hasVisualContent: true
    dimmed: !root.serverRunning && root.inboxCount === 0
    tooltipText: root.barTooltip
    fixedWidth: root.verticalBar ? -1 : Math.round(islandRow.implicitWidth + Style.space(14))
    fixedHeight: root.verticalBar ? Math.round(verticalIsland.implicitHeight + Style.space(10)) : -1
    onPressed: function(mouseButton) {
      if (mouseButton === Qt.RightButton) {
        root.focusOrLaunchApp()
      } else if (mouseButton === Qt.MiddleButton) {
        root.refreshStatus(true)
      } else {
        root.toggle()
      }
    }

    Row {
      id: islandRow
      visible: !root.verticalBar
      anchors.centerIn: parent
      spacing: Style.space(5)
      scale: button.pressScale

      T3Mark {
        anchors.verticalCenter: parent.verticalCenter
        iconSize: Math.max(12, Style.font.body)
        color: button.foreground
        accentColor: root.phaseColor(root.barLeadPhase, true)
        highlightAccent: root.serverRunning || root.inboxCount > 0
      }

      Row {
        visible: root.islandSegments.length > 0
        anchors.verticalCenter: parent.verticalCenter
        spacing: Style.space(4)

        Repeater {
          model: root.islandSegments
          delegate: Row {
            required property var modelData
            required property int index
            anchors.verticalCenter: parent.verticalCenter
            spacing: Style.space(3)

            Rectangle {
              visible: index > 0
              width: Style.space(2)
              height: Style.space(2)
              radius: 1
              anchors.verticalCenter: parent.verticalCenter
              color: root.alphaColor(button.foreground, 0.35)
            }

            Rectangle {
              width: Style.space(5)
              height: Style.space(5)
              radius: width / 2
              anchors.verticalCenter: parent.verticalCenter
              color: root.phaseColor(modelData.phase, true)
            }

            PlainText {
              anchors.verticalCenter: parent.verticalCenter
              text: modelData.text
              color: root.phaseColor(modelData.phase, true)
              font.pixelSize: Style.font.caption
              font.bold: true
            }
          }
        }
      }
    }

    Column {
      id: verticalIsland
      visible: root.verticalBar
      anchors.centerIn: parent
      spacing: Style.space(2)
      scale: button.pressScale

      T3Mark {
        anchors.horizontalCenter: parent.horizontalCenter
        iconSize: Math.max(12, Style.font.body)
        color: button.foreground
        accentColor: root.phaseColor(root.barLeadPhase, true)
        highlightAccent: root.serverRunning || root.inboxCount > 0
      }

      PlainText {
        visible: root.inboxCount > 0
        anchors.horizontalCenter: parent.horizontalCenter
        text: Commons.I18n.formatNumber(root.needsYouCount > 0 ? root.needsYouCount : root.inboxCount)
        color: root.phaseColor(root.barLeadPhase, true)
        font.pixelSize: Math.max(9, Style.font.caption - 1)
        font.bold: true
      }
    }
  }

  // Calm thread row: clean 2-line summary at rest; expands inline actions on hover or keyboard focus
  Component {
    id: threadRowComponent

    BorderSurface {
      id: rowCard
      property var threadData: null
      readonly property string tid: threadData ? String(threadData.id || "") : ""
      readonly property string envId: threadData ? String(threadData.environmentId || "") : ""
      readonly property string ph: threadData ? String(threadData.phase || "settled") : "settled"
      readonly property bool isLocal: Boolean(threadData && threadData.isLocal)
      readonly property bool canInteract: isLocal ? root.serverRunning : (envId !== "")
      readonly property bool isSelected: root.isThreadSelected(threadData)
      readonly property bool isReplying: root.replyThreadId === tid && root.replyEnvId === envId
      readonly property bool isSnoozing: root.snoozeThreadId === tid && root.snoozeEnvId === envId
      readonly property bool isPeeking: root.peekThreadId === tid && root.peekEnvId === envId
      readonly property bool showActions: canInteract && (cardHover.hovered || isSelected || isReplying || isSnoozing || isPeeking)
      readonly property color phColor: root.phaseColor(ph, false)

      width: parent ? parent.width : Style.space(376)
      radius: Style.cornerRadius
      color: showActions
        ? root.alphaColor(phColor, Math.max(0.12, T3Colors.phaseTintAlpha(ph)))
        : (ph === "approval" || ph === "input" || ph === "failed"
          ? root.alphaColor(phColor, 0.08)
          : root.softCardFill)
      implicitHeight: rowCol.implicitHeight + Style.space(16)

      Behavior on color {
        ColorAnimation { duration: Style.duration(120); easing.type: Easing.OutCubic }
      }

      // HoverHandler on the ENTIRE card so moving onto revealed buttons never collapses them
      HoverHandler { id: cardHover }

      // Subtle border highlight on hover/focus (Gestalt Common Region + interactive affordance)
      Rectangle {
        anchors.fill: parent
        radius: rowCard.radius
        color: "transparent"
        border.width: 1
        border.color: rowCard.showActions
          ? root.alphaColor(rowCard.phColor, 0.36)
          : root.alphaColor(Commons.Color.popups.text, 0.06)

        Behavior on border.color {
          ColorAnimation { duration: Style.duration(120); easing.type: Easing.OutCubic }
        }
      }

      Rectangle {
        width: Style.space(3)
        height: parent.height - Style.space(12)
        anchors.left: parent.left
        anchors.leftMargin: Style.space(5)
        anchors.verticalCenter: parent.verticalCenter
        radius: width / 2
        color: rowCard.phColor
        opacity: rowCard.showActions ? 1.0 : 0.78
      }

      Column {
        id: rowCol
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.verticalCenter: parent.verticalCenter
        anchors.leftMargin: Style.space(14)
        anchors.rightMargin: Style.space(10)
        spacing: Style.space(5)

        // Clickable compact summary header (opens directly in T3 Code desktop app; #PR pill opens PR in browser)
        Item {
          width: parent.width
          implicitHeight: summaryCol.implicitHeight

          MouseArea {
            anchors.fill: parent
            cursorShape: Qt.PointingHandCursor
            onClicked: root.openThreadInApp(rowCard.tid, rowCard.envId)
          }

          Column {
            id: summaryCol
            anchors.left: parent.left
            anchors.right: parent.right
            spacing: Style.space(3)

            RowLayout {
              width: parent.width
              spacing: Style.space(6)

              PlainText {
                visible: Boolean(threadData && threadData.pinned)
                text: "󰐃"
                color: root.subtleText
                font.pixelSize: Style.font.caption
              }

              PlainText {
                Layout.fillWidth: true
                text: threadData ? String(threadData.title || "") : ""
                font.pixelSize: Style.font.body
                font.weight: (rowCard.ph !== "settled" && rowCard.ph !== "snoozed") ? Font.DemiBold : Font.Normal
              }

              Rectangle {
                id: prBadge
                visible: Boolean(threadData && threadData.prNumber > 0)
                readonly property color prCol: root.prPillColor(threadData, rowCard.phColor)
                readonly property bool hasUrl: Boolean(threadData && threadData.prUrl)
                radius: height / 2
                color: prHover.hovered && hasUrl ? root.alphaColor(prCol, 0.24) : root.alphaColor(prCol, 0.14)
                implicitWidth: prTxt.implicitWidth + Style.space(10)
                implicitHeight: prTxt.implicitHeight + Style.space(4)

                PlainText {
                  id: prTxt
                  anchors.centerIn: parent
                  text: threadData && threadData.prNumber > 0 ? ("#" + Commons.I18n.formatNumber(threadData.prNumber)) : ""
                  color: prBadge.prCol
                  font.pixelSize: Style.font.caption
                  font.bold: true
                }

                HoverHandler { id: prHover }

                MouseArea {
                  anchors.fill: parent
                  enabled: prBadge.hasUrl
                  cursorShape: Qt.PointingHandCursor
                  onClicked: root.openPrUrl(String(threadData.prUrl || ""))
                }

                PanelToolTip {
                  visible: prHover.hovered && prBadge.hasUrl
                  text: Sanitize.plain(
                    strings.t("pr.tooltip")
                      .arg(Commons.I18n.formatNumber(threadData ? (threadData.prNumber || 0) : 0))
                      .arg(
                        threadData && threadData.prState === "merged"
                          ? strings.t("pr.mergedTag")
                          : (threadData && threadData.prChecks ? strings.t("pr.ciTag").arg(String(threadData.prChecks)) : "")
                      ),
                    140
                  )
                }
              }

              Rectangle {
                id: subagentBadge
                visible: Boolean(threadData && Number(threadData.subagentCount || 0) > 0)
                radius: height / 2
                color: root.alphaColor(root.phaseColor("working", false), 0.16)
                implicitWidth: subTxt.implicitWidth + Style.space(10)
                implicitHeight: subTxt.implicitHeight + Style.space(4)

                PlainText {
                  id: subTxt
                  anchors.centerIn: parent
                  text: threadData && Number(threadData.subagentCount || 0) > 0
                    ? ("↳ " + Commons.I18n.formatNumber(Number(threadData.subagentCount)))
                    : ""
                  color: root.phaseColor("working", false)
                  font.pixelSize: Style.font.caption
                  font.bold: true
                }

                HoverHandler { id: subHover }

                PanelToolTip {
                  visible: subHover.hovered
                  text: Sanitize.plain(
                    strings.t("subagents.tooltip").arg(Commons.I18n.formatNumber(threadData ? Number(threadData.subagentCount || 0) : 0)),
                    100
                  )
                }
              }

              PlainText {
                text: threadData ? Sanitize.relativeAge(threadData.updatedAt, root.nowMs) : ""
                color: root.subtleText
                font.pixelSize: Style.font.caption
              }
            }

            // Crisp secondary metadata line (Tier 3 typography, zero machine duplication)
            PlainText {
              width: parent.width
              visible: text !== ""
              text: {
                if (!threadData) return ""
                var parts = []
                if (rowCard.ph === "approval" || rowCard.ph === "input" || rowCard.ph === "failed") {
                  parts.push(root.phaseLabel(rowCard.ph))
                }
                var m = String(threadData.machine || "")
                var titleStr = String(threadData.title || "")
                if (m !== "" && m !== "local" && titleStr.indexOf("(" + m + ")") === -1) {
                  parts.push(m)
                }
                if (threadData.provider) parts.push(String(threadData.provider))
                if (rowCard.showActions && threadData.model && threadData.model !== "default") parts.push(String(threadData.model))
                if (threadData.branch) parts.push(String(threadData.branch))
                else if (rowCard.showActions && threadData.projectTitle) parts.push(String(threadData.projectTitle))
                return parts.join(" · ")
              }
              color: (rowCard.ph === "approval" || rowCard.ph === "input" || rowCard.ph === "failed")
                ? rowCard.phColor
                : root.dimText
              font.pixelSize: Style.font.caption
            }

            // 1-line command/tool or question preview when awaiting approval or user input
            PlainText {
              width: parent.width
              visible: (rowCard.ph === "approval" && Boolean(threadData && threadData.pendingApprovalDetail))
                || (rowCard.ph === "input" && Boolean(threadData && threadData.pendingInputPrompt))
              text: rowCard.ph === "approval"
                ? (threadData ? String(threadData.pendingApprovalDetail || "") : "")
                : (threadData ? String(threadData.pendingInputPrompt || "") : "")
              color: root.dimText
              font.family: rowCard.ph === "approval" ? "monospace" : ""
              font.italic: rowCard.ph === "input"
              font.pixelSize: Style.font.caption
            }
          }
        }

        // Hover / selection-revealed action strip (zero clutter at rest!)
        Item {
          width: parent.width
          clip: true
          implicitHeight: rowCard.showActions ? (actionsRow.implicitHeight + Style.space(6)) : 0
          height: implicitHeight
          opacity: rowCard.showActions ? 1 : 0

          Behavior on implicitHeight {
            NumberAnimation { duration: Style.duration(140); easing.type: Easing.OutCubic }
          }
          Behavior on opacity {
            NumberAnimation { duration: Style.duration(120); easing.type: Easing.OutCubic }
          }

          Rectangle {
            width: parent.width
            height: 1
            anchors.top: parent.top
            color: root.alphaColor(Commons.Color.popups.text, 0.08)
          }

          Flow {
            id: actionsRow
            width: parent.width
            anchors.top: parent.top
            anchors.topMargin: Style.space(6)
            spacing: Style.space(4)

            Button {
              visible: rowCard.ph === "approval" && Boolean(threadData && threadData.pendingApprovalId)
              bordered: true
              selected: true
              enabled: !root.actionBusy
              text: strings.t("btn.approve")
              fontSize: Math.max(9, Style.font.caption - 1)
              horizontalPadding: Style.space(6)
              verticalPadding: Style.space(2)
              onClicked: root.approveThread(rowCard.threadData)
            }

            Button {
              visible: rowCard.ph === "approval" && Boolean(threadData && threadData.pendingApprovalId)
              bordered: true
              enabled: !root.actionBusy
              text: strings.t("btn.decline")
              fontSize: Math.max(9, Style.font.caption - 1)
              horizontalPadding: Style.space(6)
              verticalPadding: Style.space(2)
              onClicked: root.declineThread(rowCard.threadData)
            }

            Button {
              visible: rowCard.ph === "working"
              bordered: true
              enabled: !root.actionBusy
              text: strings.t("btn.stop")
              fontSize: Math.max(9, Style.font.caption - 1)
              horizontalPadding: Style.space(6)
              verticalPadding: Style.space(2)
              onClicked: root.stopThread(rowCard.threadData)
            }

            Button {
              visible: rowCard.ph === "failed"
              bordered: true
              enabled: !root.actionBusy
              text: strings.t("btn.resume")
              fontSize: Math.max(9, Style.font.caption - 1)
              horizontalPadding: Style.space(6)
              verticalPadding: Style.space(2)
              onClicked: root.resumeThread(rowCard.threadData)
            }

            Button {
              visible: rowCard.ph === "snoozed"
              bordered: true
              enabled: !root.actionBusy
              text: strings.t("btn.wake")
              fontSize: Math.max(9, Style.font.caption - 1)
              horizontalPadding: Style.space(6)
              verticalPadding: Style.space(2)
              onClicked: root.wakeThread(rowCard.threadData)
            }

            Button {
              visible: rowCard.ph !== "snoozed" && rowCard.ph !== "settled"
              bordered: true
              selected: rowCard.isSnoozing
              enabled: !root.actionBusy
              text: strings.t("btn.snooze")
              fontSize: Math.max(9, Style.font.caption - 1)
              horizontalPadding: Style.space(6)
              verticalPadding: Style.space(2)
              onClicked: {
                if (rowCard.isSnoozing) {
                  root.snoozeThreadId = ""
                  root.snoozeEnvId = ""
                } else {
                  root.composerOpen = false
                  root.replyThreadId = ""
                  root.replyEnvId = ""
                  root.snoozeThreadId = rowCard.tid
                  root.snoozeEnvId = rowCard.envId
                }
              }
            }

            Button {
              bordered: true
              enabled: !root.actionBusy
              text: rowCard.ph === "settled" ? strings.t("btn.unsettle") : strings.t("btn.settle")
              fontSize: Math.max(9, Style.font.caption - 1)
              horizontalPadding: Style.space(6)
              verticalPadding: Style.space(2)
              onClicked: root.settleOrUnsettle(rowCard.threadData)
            }

            Button {
              bordered: true
              selected: rowCard.isPeeking
              text: rowCard.isPeeking ? strings.t("btn.hide") : strings.t("btn.peek")
              fontSize: Math.max(9, Style.font.caption - 1)
              horizontalPadding: Style.space(6)
              verticalPadding: Style.space(2)
              onClicked: root.peekThread(rowCard.tid, rowCard.envId)
            }

            Button {
              bordered: true
              selected: rowCard.isReplying
              text: strings.t("btn.reply")
              fontSize: Math.max(9, Style.font.caption - 1)
              horizontalPadding: Style.space(6)
              verticalPadding: Style.space(2)
              onClicked: {
                if (rowCard.isReplying) {
                  root.replyThreadId = ""
                  root.replyEnvId = ""
                } else {
                  root.composerOpen = false
                  root.snoozeThreadId = ""
                  root.snoozeEnvId = ""
                  root.replyThreadId = rowCard.tid
                  root.replyEnvId = rowCard.envId
                }
              }
            }
          }
        }

        // Inline Snooze duration picker
        RowLayout {
          visible: rowCard.isSnoozing
          width: parent.width
          spacing: Style.space(4)

          PlainText {
            text: strings.t("snooze.label")
            color: root.dimText
            font.pixelSize: Math.max(9, Style.font.caption - 1)
          }

          Repeater {
            model: [
              { id: "1h", label: strings.t("snooze.1h") },
              { id: "3h", label: strings.t("snooze.3h") },
              { id: "evening", label: strings.t("snooze.evening") },
              { id: "tomorrow", label: strings.t("snooze.tomorrow") },
              { id: "monday", label: strings.t("snooze.monday") }
            ]
            delegate: Button {
              required property var modelData
              bordered: true
              enabled: !root.actionBusy
              text: modelData.label
              fontSize: Math.max(9, Style.font.caption - 1)
              horizontalPadding: Style.space(6)
              verticalPadding: Style.space(2)
              onClicked: root.snoozeThread(rowCard.tid, modelData.id, rowCard.envId)
            }
          }

          Item { Layout.fillWidth: true }
        }

        // Inline message peek
        BorderSurface {
          visible: rowCard.isPeeking
          width: parent.width
          radius: Style.cornerRadius
          color: root.cardFill
          implicitHeight: rowPeekCol.implicitHeight + Style.space(8)

          Column {
            id: rowPeekCol
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.verticalCenter: parent.verticalCenter
            anchors.margins: Style.space(6)
            spacing: Style.space(4)

            PlainText {
              visible: root.peekLoading
              width: parent.width
              text: strings.t("threads.loadingPeek")
              color: root.dimText
              font.pixelSize: Math.max(9, Style.font.caption - 1)
            }

            PlainText {
              visible: !root.peekLoading && root.peekError !== ""
              width: parent.width
              text: root.peekError
              color: root.phaseColor("failed", false)
              font.pixelSize: Math.max(9, Style.font.caption - 1)
              wrapMode: Text.WordWrap
            }

            PlainText {
              visible: !root.peekLoading && root.peekError === "" && root.peekMessages.length === 0
              width: parent.width
              text: strings.t("threads.noMessages")
              color: root.dimText
              font.pixelSize: Math.max(9, Style.font.caption - 1)
            }

            Repeater {
              model: root.peekLoading ? [] : root.peekMessages
              delegate: Column {
                required property var modelData
                width: rowPeekCol.width
                spacing: Style.space(1)

                PlainText {
                  width: parent.width
                  text: modelData.role === "user" ? strings.t("threads.roleUser") : strings.t("threads.roleAssistant")
                  color: modelData.role === "user" ? root.phaseColor("brand", false) : root.dimText
                  font.pixelSize: Math.max(9, Style.font.caption - 1)
                  font.bold: true
                }

                PlainText {
                  width: parent.width
                  text: String(modelData.text || "")
                  font.pixelSize: Math.max(10, Style.font.caption - 1)
                  wrapMode: Text.WordWrap
                  maximumLineCount: 3
                }
              }
            }
          }
        }

        // Inline reply box
        RowLayout {
          visible: rowCard.isReplying
          width: parent.width
          spacing: Style.spacing.xs

          onVisibleChanged: {
            if (visible) {
              rowReplyInput.text = root.replyDraft
              Qt.callLater(function() { rowReplyInput.forceActiveFocus() })
            }
          }

          TextField {
            id: rowReplyInput
            Layout.fillWidth: true
            placeholderText: strings.t("threads.replyPlaceholder")
            font.pixelSize: Style.font.caption
            verticalPadding: Style.space(4)
            onTextChanged: if (rowCard.isReplying) root.replyDraft = text
            onAccepted: {
              if (text.trim() !== "" && !root.actionBusy) {
                root.sendThreadReply(rowCard.tid, text, rowCard.envId)
              }
            }
            Keys.onEscapePressed: {
              root.replyThreadId = ""
              root.replyEnvId = ""
              if (panel.loadedContent) panel.loadedContent.forceActiveFocus()
            }
          }

          Button {
            bordered: true
            selected: true
            enabled: !root.actionBusy && rowReplyInput.text.trim() !== ""
            text: root.actionBusy ? strings.t("btn.sending") : strings.t("btn.send")
            fontSize: Style.font.caption
            horizontalPadding: Style.space(8)
            verticalPadding: Style.space(4)
            onClicked: root.sendThreadReply(rowCard.tid, rowReplyInput.text, rowCard.envId)
          }
        }
      }
    }
  }

  KeyboardPanel {
    id: panel
    anchorItem: button
    owner: root
    bar: root.bar
    open: root.opened
    focusTarget: panel.loadedContent
    contentWidth: panel.fittedContentWidth(Style.space(390))
    contentHeight: panel.fittedContentHeight(panel.loadedContentHeight, Style.space(620))

    content: PanelKeyCatcher {
      id: keyCatcher
      anchors.fill: parent
      implicitHeight: contentCol.implicitHeight
      onCloseRequested: {
        if (root.composerOpen) { root.composerOpen = false; return }
        if (root.replyThreadId !== "") { root.replyThreadId = ""; root.replyEnvId = ""; return }
        if (root.snoozeThreadId !== "") { root.snoozeThreadId = ""; root.snoozeEnvId = ""; return }
        if (root.searchOpen) { root.searchOpen = false; root.filterQuery = ""; return }
        root.close()
      }
      onTabRequested: function(direction) { root.switchPanel(direction) }
      onMoveRequested: function(dx, dy) {
        if (dy !== 0) root.moveCursor(dy > 0 ? 1 : -1)
      }
      onActivateRequested: {
        if (root.cursorThread) {
          root.openThreadInApp(String(root.cursorThread.id), String(root.cursorThread.environmentId || ""))
        }
      }
      onTextKey: function(t) {
        if (t === "j") root.moveCursor(1)
        else if (t === "k") root.moveCursor(-1)
        else if (t === "/") {
          root.searchOpen = true
          Qt.callLater(function() { filterInput.forceActiveFocus() })
        } else if (t === "n" && root.serverRunning && root.projects.length > 0) {
          root.composerOpen = !root.composerOpen
          if (root.composerOpen) {
            root.replyThreadId = ""
            root.replyEnvId = ""
            root.snoozeThreadId = ""
            root.snoozeEnvId = ""
            Qt.callLater(function() { newThreadInput.forceActiveFocus() })
          }
        } else if (t === "s") root.showSettled = !root.showSettled
        else if (t === "f") root.focusOrLaunchApp()
        else if (t === "g") root.refreshStatus(true)
        else if (t === "a" && root.cursorThread && root.cursorThread.phase === "approval" && root.cursorThread.pendingApprovalId) {
          root.approveThread(root.cursorThread)
        } else if (t === "d" && root.cursorThread && root.cursorThread.phase === "approval" && root.cursorThread.pendingApprovalId) {
          root.declineThread(root.cursorThread)
        } else if (t === "x" && root.cursorThread && root.cursorThread.phase === "working") {
          root.stopThread(root.cursorThread)
        } else if (t === "e" && root.cursorThread) root.settleOrUnsettle(root.cursorThread)
        else if (t === "w" && root.cursorThread && root.cursorThread.phase === "snoozed") root.wakeThread(root.cursorThread)
        else if (t === "z" && root.cursorThread && root.cursorThread.phase !== "snoozed" && root.cursorThread.phase !== "settled") {
          root.composerOpen = false
          root.replyThreadId = ""
          root.replyEnvId = ""
          root.snoozeThreadId = String(root.cursorThread.id)
          root.snoozeEnvId = String(root.cursorThread.environmentId || "")
        } else if (t === "r" && root.cursorThread) {
          root.composerOpen = false
          root.snoozeThreadId = ""
          root.snoozeEnvId = ""
          root.replyThreadId = String(root.cursorThread.id)
          root.replyEnvId = String(root.cursorThread.environmentId || "")
        } else if (t === "p" && root.cursorThread) {
          root.peekThread(String(root.cursorThread.id), String(root.cursorThread.environmentId || ""))
        } else if (t === "P" && root.cursorThread) {
          root.pinOrUnpin(root.cursorThread)
        }
      }

      Flickable {
        id: scrollArea
        anchors.fill: parent
        contentWidth: width
        contentHeight: contentCol.implicitHeight
        clip: true
        boundsBehavior: Flickable.StopAtBounds
        flickableDirection: Flickable.VerticalFlick
        interactive: contentHeight > height
        ScrollBar.vertical: ScrollBar { policy: ScrollBar.AsNeeded }

        Column {
          id: contentCol
          width: scrollArea.width
          spacing: Style.space(10)

          // Clean single-line header (Tier 1 typography + calm status dot — aligned to unified 4px Swiss rail)
          RowLayout {
            width: parent.width
            spacing: Style.space(7)

            T3Mark {
              Layout.leftMargin: Style.space(4)
              iconSize: Style.font.subtitle + 1
              color: Commons.Color.popups.text
              accentColor: root.phaseColor(root.barLeadPhase, false)
              highlightAccent: true
            }

            PlainText {
              text: strings.t("title")
              font.pixelSize: Style.font.subtitle
              font.bold: true
            }

            Rectangle {
              id: liveDot
              width: Style.space(7)
              height: Style.space(7)
              radius: width / 2
              color: root.serverRunning ? root.phaseColor(root.barLeadPhase, false) : root.subtleText
              opacity: root.syncingFleet ? 0.45 : 1.0

              Behavior on opacity {
                NumberAnimation { duration: Style.duration(220); easing.type: Easing.OutCubic }
              }

              HoverHandler { id: dotHover }
              PanelToolTip {
                visible: dotHover.hovered
                text: Sanitize.plain(
                  root.syncingFleet
                    ? strings.t("fleet.syncing")
                    : (root.serverRunning ? strings.t("status.running") : strings.t("status.stopped")),
                  60
                )
              }
            }

            Item { Layout.fillWidth: true }

            PanelActionButton {
              iconText: "󰍉"
              tooltipText: Sanitize.plain(strings.t("btn.search"), 80)
              onClicked: {
                root.searchOpen = !root.searchOpen
                if (root.searchOpen) Qt.callLater(function() { filterInput.forceActiveFocus() })
                else { root.filterQuery = ""; keyCatcher.forceActiveFocus() }
              }
            }

            PanelActionButton {
              iconText: "󰐕"
              tooltipText: Sanitize.plain(strings.t("btn.newThread"), 80)
              onClicked: {
                if (!root.serverRunning || root.projects.length === 0) return
                root.composerOpen = !root.composerOpen
                if (root.composerOpen) {
                  root.replyThreadId = ""
                  root.replyEnvId = ""
                  root.snoozeThreadId = ""
                  root.snoozeEnvId = ""
                  Qt.callLater(function() { newThreadInput.forceActiveFocus() })
                } else {
                  keyCatcher.forceActiveFocus()
                }
              }
            }

            PanelActionButton {
              iconText: "󰍹"
              tooltipText: Sanitize.plain(
                root.windowOpen && root.windowTitle !== ""
                  ? strings.t("btn.focusWindow").arg(root.windowTitle).arg(root.windowWorkspace || "?")
                  : (root.windowOpen ? strings.t("btn.focus") : strings.t("btn.launch")),
                140
              )
              onClicked: root.focusOrLaunchApp()
            }

            PanelActionButton {
              iconText: "󰑐"
              tooltipText: Sanitize.plain(strings.t("btn.refresh"), 80)
              onClicked: root.refreshStatus(true)
            }
          }

          // Collapsible Search Bar (shown only when `/` pressed or Search icon clicked)
          TextField {
            id: filterInput
            visible: root.searchOpen || root.filterQuery !== ""
            width: parent.width
            placeholderText: strings.t("filter.placeholder")
            text: root.filterQuery
            font.pixelSize: Style.font.caption
            verticalPadding: Style.space(4)
            onTextChanged: {
              root.filterQuery = text
              root.cursorIndex = root.visibleNavThreads.length > 0 ? 0 : -1
            }
            onAccepted: {
              if (root.cursorThread) {
                root.openThreadInApp(String(root.cursorThread.id), String(root.cursorThread.environmentId || ""))
              }
            }
            Keys.onDownPressed: root.moveCursor(1)
            Keys.onUpPressed: root.moveCursor(-1)
            Keys.onEscapePressed: {
              text = ""
              root.searchOpen = false
              keyCatcher.forceActiveFocus()
            }
          }

          // Collapsible New Thread Composer
          BorderSurface {
            visible: root.composerOpen
            width: parent.width
            radius: Style.cornerRadius
            color: root.alphaColor(root.phaseColor("brand", false), 0.14)
            implicitHeight: compCol.implicitHeight + Style.space(12)

            Column {
              id: compCol
              anchors.left: parent.left
              anchors.right: parent.right
              anchors.verticalCenter: parent.verticalCenter
              anchors.margins: Style.space(8)
              spacing: Style.space(6)

              PlainText {
                width: parent.width
                text: strings.t("section.newThread")
                color: root.phaseColor("brand", false)
                font.pixelSize: Style.font.caption
                font.bold: true
              }

              Flow {
                width: parent.width
                spacing: Style.space(4)
                visible: root.projects.length > 1

                Repeater {
                  model: root.projects
                  delegate: Button {
                    required property var modelData
                    bordered: true
                    selected: String(modelData.id) === root.selectedProjectId
                    text: String(modelData.title || modelData.id)
                    fontSize: Math.max(10, Style.font.caption - 1)
                    horizontalPadding: Style.space(6)
                    verticalPadding: Style.space(2)
                    onClicked: root.selectedProjectId = String(modelData.id)
                  }
                }
              }

              Flow {
                width: parent.width
                spacing: Style.space(4)
                visible: root.providers.length > 0

                Button {
                  bordered: true
                  selected: root.selectedProviderId === ""
                  text: strings.t("btn.autoProvider")
                  fontSize: Math.max(9, Style.font.caption - 1)
                  horizontalPadding: Style.space(6)
                  verticalPadding: Style.space(2)
                  onClicked: {
                    root.selectedProviderId = ""
                    root.selectedModelSlug = ""
                  }
                }

                Repeater {
                  model: root.providers
                  delegate: Button {
                    required property var modelData
                    visible: Boolean(modelData.defaultModel)
                    bordered: true
                    selected: root.selectedProviderId === String(modelData.id)
                    text: String(modelData.label || modelData.id)
                    fontSize: Math.max(9, Style.font.caption - 1)
                    horizontalPadding: Style.space(6)
                    verticalPadding: Style.space(2)
                    onClicked: {
                      root.selectedProviderId = String(modelData.id || "")
                      root.selectedModelSlug = String(modelData.defaultModel || "")
                    }
                  }
                }

                Button {
                  bordered: true
                  selected: root.newThreadWorktree
                  text: (root.newThreadWorktree ? "󰘬 " : "") + strings.t("btn.worktree")
                  fontSize: Math.max(9, Style.font.caption - 1)
                  horizontalPadding: Style.space(6)
                  verticalPadding: Style.space(2)
                  onClicked: root.newThreadWorktree = !root.newThreadWorktree
                }
              }

              RowLayout {
                width: parent.width
                spacing: Style.space(5)

                TextField {
                  id: newThreadInput
                  Layout.fillWidth: true
                  placeholderText: strings.t("newThread.placeholder")
                  text: root.composerDraft
                  font.pixelSize: Style.font.caption
                  verticalPadding: Style.space(4)
                  onTextChanged: root.composerDraft = text
                  onAccepted: {
                    if (text.trim() !== "" && !root.actionBusy) root.startNewThread(text)
                  }
                  Keys.onEscapePressed: {
                    root.composerOpen = false
                    keyCatcher.forceActiveFocus()
                  }
                }

                Button {
                  bordered: true
                  enabled: !root.actionBusy && newThreadInput.text.trim() !== ""
                  text: strings.t("btn.draftInApp")
                  fontSize: Style.font.caption
                  horizontalPadding: Style.space(6)
                  verticalPadding: Style.space(4)
                  onClicked: root.openDraftInApp(newThreadInput.text)
                }

                Button {
                  bordered: true
                  selected: true
                  enabled: !root.actionBusy && newThreadInput.text.trim() !== ""
                  text: root.actionBusy ? strings.t("btn.starting") : strings.t("btn.start")
                  fontSize: Style.font.caption
                  horizontalPadding: Style.space(8)
                  verticalPadding: Style.space(4)
                  onClicked: root.startNewThread(newThreadInput.text)
                }
              }
            }
          }

          // Active machine filter indicator chip (only shown when filtered to a specific machine)
          RowLayout {
            visible: root.selectedMachine !== "all"
            width: parent.width
            spacing: Style.space(4)

            PlainText {
              text: {
                if (root.selectedMachine === "local") return strings.t("filter.active").arg(strings.t("filter.local"))
                for (var i = 0; i < root.environments.length; i++) {
                  if (String(root.environments[i].id) === root.selectedMachine) {
                    return strings.t("filter.active").arg(String(root.environments[i].label || ""))
                  }
                }
                return strings.t("filter.activeGeneric")
              }
              color: root.phaseColor("brand", false)
              font.pixelSize: Style.font.caption
              font.bold: true
              Layout.fillWidth: true
            }

            Button {
              bordered: true
              text: strings.t("filter.all")
              fontSize: Math.max(9, Style.font.caption - 1)
              horizontalPadding: Style.space(6)
              verticalPadding: Style.space(2)
              onClicked: root.selectedMachine = "all"
            }
          }

          PanelSeparator {}

          // 1. Needs You (collapsible — aligned to unified 4px Swiss rail)
          Column {
            visible: root.needsYouList.length > 0
            width: parent.width
            spacing: Style.space(6)

            Rectangle {
              width: parent.width
              implicitHeight: Style.space(24)
              radius: Style.cornerRadius
              color: nyShelfHover.hovered ? root.softCardFill : "transparent"

              HoverHandler { id: nyShelfHover }
              MouseArea {
                anchors.fill: parent
                cursorShape: Qt.PointingHandCursor
                onClicked: root.expandNeedsYou = !root.expandNeedsYou
              }

              RowLayout {
                anchors.fill: parent
                anchors.leftMargin: Style.space(4)
                anchors.rightMargin: Style.space(4)

                PlainText {
                  text: (root.expandNeedsYou ? "▾ " : "▸ ") + strings.t("section.needsYou")
                  color: root.phaseColor("approval", false)
                  font.pixelSize: Style.font.caption
                  font.bold: true
                  Layout.fillWidth: true
                }

                PlainText {
                  text: Commons.I18n.formatNumber(root.needsYouList.length)
                  color: root.alphaColor(root.phaseColor("approval", false), 0.85)
                  font.pixelSize: Style.font.caption
                  font.bold: true
                }
              }
            }

            Repeater {
              model: (root.expandNeedsYou || root.filterQuery.trim() !== "") ? root.needsYouList : []
              delegate: Loader {
                required property var modelData
                width: contentCol.width
                sourceComponent: threadRowComponent
                onLoaded: item.threadData = modelData
                onModelDataChanged: if (item) item.threadData = modelData
              }
            }
          }

          // 2. Working (collapsible — aligned to unified 4px Swiss rail)
          Column {
            visible: root.workingList.length > 0
            width: parent.width
            spacing: Style.space(6)

            Rectangle {
              width: parent.width
              implicitHeight: Style.space(24)
              radius: Style.cornerRadius
              color: wkShelfHover.hovered ? root.softCardFill : "transparent"

              HoverHandler { id: wkShelfHover }
              MouseArea {
                anchors.fill: parent
                cursorShape: Qt.PointingHandCursor
                onClicked: root.expandWorking = !root.expandWorking
              }

              RowLayout {
                anchors.fill: parent
                anchors.leftMargin: Style.space(4)
                anchors.rightMargin: Style.space(4)

                PlainText {
                  text: (root.expandWorking ? "▾ " : "▸ ") + strings.t("section.working")
                  color: root.phaseColor("working", false)
                  font.pixelSize: Style.font.caption
                  font.bold: true
                  Layout.fillWidth: true
                }

                PlainText {
                  text: Commons.I18n.formatNumber(root.workingList.length)
                  color: root.alphaColor(root.phaseColor("working", false), 0.85)
                  font.pixelSize: Style.font.caption
                  font.bold: true
                }
              }
            }

            Repeater {
              model: (root.expandWorking || root.filterQuery.trim() !== "") ? root.workingList : []
              delegate: Loader {
                required property var modelData
                width: contentCol.width
                sourceComponent: threadRowComponent
                onLoaded: item.threadData = modelData
                onModelDataChanged: if (item) item.threadData = modelData
              }
            }
          }

          // 3. Ready to Review (collapsible — aligned to unified 4px Swiss rail)
          Column {
            visible: root.readyList.length > 0
            width: parent.width
            spacing: Style.space(6)

            Rectangle {
              width: parent.width
              implicitHeight: Style.space(24)
              radius: Style.cornerRadius
              color: rdShelfHover.hovered ? root.softCardFill : "transparent"

              HoverHandler { id: rdShelfHover }
              MouseArea {
                anchors.fill: parent
                cursorShape: Qt.PointingHandCursor
                onClicked: root.expandReady = !root.expandReady
              }

              RowLayout {
                anchors.fill: parent
                anchors.leftMargin: Style.space(4)
                anchors.rightMargin: Style.space(4)

                PlainText {
                  text: (root.expandReady ? "▾ " : "▸ ") + strings.t("section.ready")
                  color: root.phaseColor("ready", false)
                  font.pixelSize: Style.font.caption
                  font.bold: true
                  Layout.fillWidth: true
                }

                PlainText {
                  text: Commons.I18n.formatNumber(root.readyList.length)
                  color: root.alphaColor(root.phaseColor("ready", false), 0.85)
                  font.pixelSize: Style.font.caption
                  font.bold: true
                }
              }
            }

            Repeater {
              model: (root.expandReady || root.filterQuery.trim() !== "") ? root.readyList : []
              delegate: Loader {
                required property var modelData
                width: contentCol.width
                sourceComponent: threadRowComponent
                onLoaded: item.threadData = modelData
                onModelDataChanged: if (item) item.threadData = modelData
              }
            }
          }

          // Honest Offline state (when T3 Code server isn't running and no cached fleet threads exist)
          BorderSurface {
            visible: !root.serverRunning && root.threads.length === 0 && root.filterQuery.trim() === ""
            width: parent.width
            radius: Style.cornerRadius
            color: root.softCardFill
            implicitHeight: offlineCol.implicitHeight + Style.space(18)

            Column {
              id: offlineCol
              anchors.centerIn: parent
              width: parent.width - Style.space(16)
              spacing: Style.space(6)

              PlainText {
                width: parent.width
                horizontalAlignment: Text.AlignHCenter
                text: strings.t("offline.title")
                color: root.dimText
                font.pixelSize: Style.font.body
                font.bold: true
              }

              PlainText {
                width: parent.width
                horizontalAlignment: Text.AlignHCenter
                text: strings.t("offline.sub")
                color: root.subtleText
                font.pixelSize: Style.font.caption
                wrapMode: Text.WordWrap
              }

              Button {
                anchors.horizontalCenter: parent.horizontalCenter
                bordered: true
                selected: true
                text: "󰍹 " + strings.t("offline.launchBtn")
                fontSize: Style.font.caption
                horizontalPadding: Style.space(10)
                verticalPadding: Style.space(4)
                onClicked: root.focusOrLaunchApp()
              }
            }
          }

          // Inbox Zero state (shown when live or when filtered to zero matches)
          BorderSurface {
            visible: (root.serverRunning || root.threads.length > 0 || root.filterQuery.trim() !== "")
              && root.needsYouList.length === 0 && root.workingList.length === 0 && root.readyList.length === 0
            width: parent.width
            radius: Style.cornerRadius
            color: root.softCardFill
            implicitHeight: zeroCol.implicitHeight + Style.space(16)

            Column {
              id: zeroCol
              anchors.centerIn: parent
              width: parent.width - Style.space(16)
              spacing: Style.space(2)

              PlainText {
                width: parent.width
                horizontalAlignment: Text.AlignHCenter
                text: root.filterQuery.trim() !== ""
                  ? strings.t("inboxZero.filtered").arg(root.filterQuery.trim())
                  : ("󰗠 " + strings.t("inboxZero.title"))
                color: root.filterQuery.trim() !== "" ? root.dimText : root.phaseColor("ready", false)
                font.pixelSize: Style.font.body
                font.bold: true
              }

              PlainText {
                visible: root.filterQuery.trim() === ""
                width: parent.width
                horizontalAlignment: Text.AlignHCenter
                text: strings.t("inboxZero.sub")
                color: root.dimText
                font.pixelSize: Style.font.caption
              }
            }
          }

          // 4. Collapsible Snoozed shelf (folded by default — Gestalt Similarity across shelf headers)
          Column {
            visible: root.snoozedList.length > 0
            width: parent.width
            spacing: Style.space(6)

            Rectangle {
              width: parent.width
              implicitHeight: Style.space(26)
              radius: Style.cornerRadius
              color: snoozedShelfHover.hovered ? root.softCardFill : "transparent"

              HoverHandler { id: snoozedShelfHover }
              MouseArea {
                anchors.fill: parent
                cursorShape: Qt.PointingHandCursor
                onClicked: root.showSnoozed = !root.showSnoozed
              }

              RowLayout {
                anchors.fill: parent
                anchors.leftMargin: Style.space(4)
                anchors.rightMargin: Style.space(4)

                PlainText {
                  text: (root.showSnoozed || root.filterQuery.trim() !== "" ? "▾ " : "▸ ") + strings.t("section.snoozed")
                  color: root.dimText
                  font.pixelSize: Style.font.caption
                  font.weight: Font.Medium
                  Layout.fillWidth: true
                }

                PlainText {
                  text: Commons.I18n.formatNumber(root.snoozedList.length)
                  color: root.subtleText
                  font.pixelSize: Style.font.caption
                }
              }
            }

            Repeater {
              model: (root.showSnoozed || root.filterQuery.trim() !== "") ? root.snoozedList : []
              delegate: Loader {
                required property var modelData
                width: contentCol.width
                sourceComponent: threadRowComponent
                onLoaded: item.threadData = modelData
                onModelDataChanged: if (item) item.threadData = modelData
              }
            }
          }

          // 5. Collapsible Settled shelf (folded by default)
          Column {
            visible: root.settledList.length > 0
            width: parent.width
            spacing: Style.space(6)

            Rectangle {
              width: parent.width
              implicitHeight: Style.space(26)
              radius: Style.cornerRadius
              color: settledShelfHover.hovered ? root.softCardFill : "transparent"

              HoverHandler { id: settledShelfHover }
              MouseArea {
                anchors.fill: parent
                cursorShape: Qt.PointingHandCursor
                onClicked: root.showSettled = !root.showSettled
              }

              RowLayout {
                anchors.fill: parent
                anchors.leftMargin: Style.space(4)
                anchors.rightMargin: Style.space(4)

                PlainText {
                  text: (root.showSettled || root.filterQuery.trim() !== "" ? "▾ " : "▸ ") + strings.t("section.settled")
                  color: root.dimText
                  font.pixelSize: Style.font.caption
                  font.weight: Font.Medium
                  Layout.fillWidth: true
                }

                PlainText {
                  text: Commons.I18n.formatNumber(root.settledList.length)
                  color: root.subtleText
                  font.pixelSize: Style.font.caption
                }
              }
            }

            Repeater {
              model: (root.showSettled || root.filterQuery.trim() !== "") ? root.settledList : []
              delegate: Loader {
                required property var modelData
                width: contentCol.width
                sourceComponent: threadRowComponent
                onLoaded: item.threadData = modelData
                onModelDataChanged: if (item) item.threadData = modelData
              }
            }
          }

          PanelSeparator {}

          // 6. Collapsible Fleet & Tools drawer (folded by default — zero clutter!)
          Column {
            width: parent.width
            spacing: Style.space(6)

            Rectangle {
              width: parent.width
              implicitHeight: Style.space(26)
              radius: Style.cornerRadius
              color: fleetShelfHover.hovered ? root.softCardFill : "transparent"

              HoverHandler { id: fleetShelfHover }
              MouseArea {
                anchors.fill: parent
                cursorShape: Qt.PointingHandCursor
                onClicked: root.showFleetDrawer = !root.showFleetDrawer
              }

              RowLayout {
                anchors.fill: parent
                anchors.leftMargin: Style.space(4)
                anchors.rightMargin: Style.space(4)

                PlainText {
                  text: (root.showFleetDrawer ? "▾ " : "▸ ") + strings.t("section.fleetTools")
                  color: root.dimText
                  font.pixelSize: Style.font.caption
                  font.weight: Font.Medium
                  Layout.fillWidth: true
                }

                Rectangle {
                  visible: root.totalEnvs > 0
                  readonly property color flCol: (root.minBestAvailPercent >= 0 && root.minBestAvailPercent <= 10)
                    ? root.phaseColor("failed", false)
                    : (root.reachableEnvs === root.totalEnvs && root.fleetSynced ? root.phaseColor("ready", false) : root.subtleText)
                  radius: height / 2
                  color: root.alphaColor(flCol, 0.14)
                  implicitWidth: flTxt.implicitWidth + Style.space(10)
                  implicitHeight: flTxt.implicitHeight + Style.space(3)

                  PlainText {
                    id: flTxt
                    anchors.centerIn: parent
                    text: strings.t("fleet.summary")
                      .arg(Commons.I18n.formatNumber(root.reachableEnvs))
                      .arg(Commons.I18n.formatNumber(root.totalEnvs))
                    color: parent.flCol
                    font.pixelSize: Style.font.caption
                    font.weight: Font.Medium
                  }
                }
              }
            }

            Column {
              visible: root.showFleetDrawer
              width: parent.width
              spacing: Style.space(6)

              // Live Multi-Account Provider Availability Strip (deduped across local + fleet)
              Flow {
                visible: root.providerGroups.length > 0
                width: parent.width
                spacing: Style.space(5)

                Repeater {
                  model: root.providerGroups
                  delegate: Rectangle {
                    required property var modelData
                    readonly property int bestAvail: Number(modelData.bestAvailPercent || 0)
                    readonly property int acctCount: Number(modelData.accountCount || 1)
                    readonly property color qCol: root.availColor(bestAvail)

                    radius: height / 2
                    color: root.alphaColor(qCol, qHover.hovered ? 0.22 : 0.13)
                    implicitWidth: qRow.implicitWidth + Style.space(12)
                    implicitHeight: qRow.implicitHeight + Style.space(5)

                    Row {
                      id: qRow
                      anchors.centerIn: parent
                      spacing: Style.space(4)

                      Rectangle {
                        width: Style.space(5)
                        height: Style.space(5)
                        radius: width / 2
                        anchors.verticalCenter: parent.verticalCenter
                        color: qCol
                      }

                      PlainText {
                        anchors.verticalCenter: parent.verticalCenter
                        text: {
                          var lbl = String(modelData.label || "")
                          if (acctCount <= 1) {
                            return lbl + " " + Commons.I18n.formatNumber(bestAvail) + "%"
                          }
                          var accts = (modelData.accounts && modelData.accounts.length > 0) ? modelData.accounts : []
                          var pcts = []
                          for (var i = 0; i < Math.min(3, accts.length); i++) {
                            pcts.push(Commons.I18n.formatNumber(Number(accts[i].availPercent || 0)) + "%")
                          }
                          var summary = pcts.length > 0
                            ? pcts.join(" / ")
                            : (Commons.I18n.formatNumber(bestAvail) + "%")
                          return lbl + " ×" + Commons.I18n.formatNumber(acctCount) + " · " + summary
                        }
                        color: qCol
                        font.pixelSize: Style.font.caption
                        font.weight: Font.DemiBold
                      }
                    }

                    HoverHandler { id: qHover }

                    PanelToolTip {
                      visible: qHover.hovered
                      text: Sanitize.plain(root.formatGroupTooltip(modelData), 240)
                    }
                  }
                }
              }

              Flow {
                visible: root.environments.length > 0
                width: parent.width
                spacing: Style.space(4)

                Button {
                  bordered: true
                  selected: root.selectedMachine === "all"
                  text: strings.t("filter.all")
                  fontSize: Math.max(10, Style.font.caption - 1)
                  horizontalPadding: Style.space(7)
                  verticalPadding: Style.space(2)
                  onClicked: root.selectedMachine = "all"
                }

                Button {
                  bordered: true
                  selected: root.selectedMachine === "local"
                  text: strings.t("filter.local")
                  fontSize: Math.max(10, Style.font.caption - 1)
                  horizontalPadding: Style.space(7)
                  verticalPadding: Style.space(2)
                  onClicked: root.selectedMachine = "local"
                }

                Repeater {
                  model: root.environments
                  delegate: BorderSurface {
                    required property var modelData
                    readonly property bool isSel: root.selectedMachine === String(modelData.id)
                    readonly property int att: Number(modelData.attentionCount || 0)
                    readonly property int act: Number(modelData.activeCount || 0)
                    readonly property color dotColor: modelData.fenced || modelData.status === "unreachable"
                      ? root.phaseColor("failed", false)
                      : (att > 0 ? root.phaseColor("approval", false)
                        : (act > 0 ? root.phaseColor("working", false)
                          : (modelData.reachable ? root.phaseColor("ready", false) : root.subtleText)))

                    radius: Style.cornerRadius
                    color: isSel
                      ? root.alphaColor(dotColor, 0.22)
                      : (envChipHover.hovered ? root.alphaColor(dotColor, 0.14) : root.softCardFill)
                    implicitWidth: chipRow.implicitWidth + Style.space(12)
                    implicitHeight: chipRow.implicitHeight + Style.space(6)

                    Row {
                      id: chipRow
                      anchors.centerIn: parent
                      spacing: Style.space(4)

                      Rectangle {
                        width: Style.space(5)
                        height: Style.space(5)
                        radius: width / 2
                        anchors.verticalCenter: parent.verticalCenter
                        color: dotColor
                      }

                      PlainText {
                        anchors.verticalCenter: parent.verticalCenter
                        text: String(modelData.label || "")
                        font.pixelSize: Math.max(10, Style.font.caption - 1)
                        font.bold: isSel || att > 0 || act > 0
                      }

                      PlainText {
                        visible: att + act > 0
                        anchors.verticalCenter: parent.verticalCenter
                        text: Commons.I18n.formatNumber(att + act)
                        color: dotColor
                        font.pixelSize: Math.max(9, Style.font.caption - 2)
                        font.bold: true
                      }
                    }

                    HoverHandler { id: envChipHover }
                    MouseArea {
                      anchors.fill: parent
                      acceptedButtons: Qt.LeftButton | Qt.RightButton
                      cursorShape: Qt.PointingHandCursor
                      onClicked: function(mouse) {
                        if (mouse.button === Qt.RightButton) {
                          root.openEnvInApp(String(modelData.id))
                        } else {
                          root.selectedMachine = isSel ? "all" : String(modelData.id)
                        }
                      }
                    }

                    PanelToolTip {
                      visible: envChipHover.hovered
                      text: Sanitize.plain(
                        modelData.fenced
                          ? strings.t("fleet.fenced")
                          : (modelData.status === "unreachable"
                            ? strings.t("fleet.unreachable")
                            : strings.t("fleet.jumpHint").arg(String(modelData.label || ""))),
                        140
                      )
                    }
                  }
                }
              }

              RowLayout {
                width: parent.width
                spacing: Style.space(5)

                Button {
                  Layout.fillWidth: true
                  bordered: true
                  enabled: root.projects.length > 0 || root.windowOpen
                  text: "󰍹 " + strings.t("btn.openProject")
                  fontSize: Style.font.caption
                  horizontalPadding: Style.space(6)
                  verticalPadding: Style.space(3)
                  onClicked: root.openProjectInApp(root.selectedProjectId)
                }

                Button {
                  Layout.fillWidth: true
                  bordered: true
                  enabled: root.serverRunning
                  text: "󰌗 " + strings.t("btn.pairQr")
                  fontSize: Style.font.caption
                  horizontalPadding: Style.space(6)
                  verticalPadding: Style.space(3)
                  onClicked: root.openPairQr()
                }
              }
            }
          }

          // Balanced Footer: calm keyboard legend on left ↔ subtle T3 Spy Pig telemetry pill on right
          RowLayout {
            id: telFooter
            width: parent.width
            spacing: Style.space(6)

            PlainText {
              Layout.fillWidth: true
              Layout.leftMargin: Style.space(4)
              text: root.telemetryNeedsRestart ? strings.t("telemetry.restartNote") : strings.t("footer.hints")
              color: root.subtleText
              font.pixelSize: Style.font.caption
            }

            Rectangle {
              id: telPill
              Layout.rightMargin: Style.space(0)
              readonly property color stateCol: root.telemetryEnabled
                ? root.phaseColor("approval", false)
                : root.phaseColor("ready", false)
              radius: height / 2
              color: hogMouse.containsMouse ? root.alphaColor(stateCol, 0.16) : "transparent"
              opacity: hogMouse.containsMouse ? 1.0 : 0.92
              implicitWidth: telPillRow.implicitWidth + Style.space(10)
              implicitHeight: telPillRow.implicitHeight + Style.space(4)

              Behavior on color {
                ColorAnimation { duration: Style.duration(120); easing.type: Easing.OutCubic }
              }
              Behavior on opacity {
                NumberAnimation { duration: Style.duration(120); easing.type: Easing.OutCubic }
              }

              Row {
                id: telPillRow
                anchors.centerIn: parent
                spacing: Style.space(6)

                Image {
                  id: hogImage
                  width: Style.space(22)
                  height: Style.space(22)
                  anchors.verticalCenter: parent.verticalCenter
                  source: Qt.resolvedUrl(root.telemetryEnabled ? "assets/t3-hog-fed.png" : "assets/t3-hog-fullstop.png")
                  fillMode: Image.PreserveAspectFit
                  smooth: true
                  mipmap: true
                  asynchronous: false
                  scale: hogMouse.containsMouse ? 1.12 : 1.0

                  Behavior on scale {
                    NumberAnimation { duration: Style.duration(140); easing.type: Easing.OutCubic }
                  }
                }

                PlainText {
                  anchors.verticalCenter: parent.verticalCenter
                  text: root.telemetryEnabled ? strings.t("telemetry.titleOn") : strings.t("telemetry.titleOff")
                  color: hogMouse.containsMouse ? telPill.stateCol : root.dimText
                  font.pixelSize: Style.font.caption
                  font.weight: Font.Medium
                }
              }

              MouseArea {
                id: hogMouse
                anchors.fill: parent
                hoverEnabled: true
                cursorShape: Qt.PointingHandCursor
                enabled: !root.actionBusy
                onClicked: root.toggleTelemetry()
              }

              PanelToolTip {
                visible: hogMouse.containsMouse
                text: Sanitize.plain(
                  root.telemetryEnabled ? strings.t("telemetry.tooltipOn") : strings.t("telemetry.tooltipOff"),
                  120
                )
              }
            }
          }

          // Action feedback toast banner
          BorderSurface {
            visible: root.toastText !== ""
            width: parent.width
            radius: Style.cornerRadius
            color: root.alphaColor(root.phaseColor(root.toastIsError ? "failed" : "brand", false), 0.18)
            implicitHeight: toastLabel.implicitHeight + Style.space(10)

            PlainText {
              id: toastLabel
              anchors.left: parent.left
              anchors.right: parent.right
              anchors.verticalCenter: parent.verticalCenter
              anchors.margins: Style.space(8)
              text: root.toastText
              color: root.phaseColor(root.toastIsError ? "failed" : "brand", false)
              font.pixelSize: Style.font.caption
              font.bold: true
              wrapMode: Text.WordWrap
            }
          }
        }
      }
    }
  }
}
