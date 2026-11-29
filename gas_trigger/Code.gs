/**
 * Delta 1-Minute 4-Shift Collector — Google Apps Script Cloud Dispatcher
 *
 * Repository: prashantkumar564t-sudo/delta-liquidity-monitor
 * Workflow: .github/workflows/delta_1m_4shift_collector.yml
 *
 * Daily Schedule (Asia/Kolkata / IST):
 *   1. 05:30 IST — Asia Early / Pre-Market Liquidity
 *   2. 11:30 IST — Asian Midday / European Pre-Open
 *   3. 17:00 IST — Delta Daily Settlement Window (17:00-17:30 IST)
 *   4. 23:30 IST — US Regular Session / High-Beta Evening
 *
 * Budget & Duration:
 *   4 shifts x 5 hours (300 min) = 20 hours/day cloud collection.
 *   Repository is PUBLIC (unlimited GitHub Actions minutes).
 *   Leaves ~1 hour handover/upload buffer before GitHub's 360-minute hard cutoff.
 *
 * Script Properties required (Project Settings -> Script Properties):
 *   - GITHUB_PAT or GITHUB_TOKEN : GitHub Fine-grained PAT with Actions: Read & Write
 *   - GITHUB_OWNER (optional)    : Default "prashantkumar564t-sudo"
 *   - GITHUB_REPO  (optional)    : Default "delta-liquidity-monitor"
 */

const REPO_OWNER = "prashantkumar564t-sudo";
const REPO_NAME = "delta-liquidity-monitor";
const WORKFLOW_FILE = "delta_1m_4shift_collector.yml";
const DEFAULT_SHIFT_DURATION = "300";
const DEFAULT_SMOKE_DURATION = "2";

const SHIFT_HANDLERS = [
  { handler: "triggerShift0530Ist", label: "05:30_IST", hour: 5, minute: 30 },
  { handler: "triggerShift1130Ist", label: "11:30_IST", hour: 11, minute: 30 },
  { handler: "triggerShift1700Ist", label: "17:00_IST", hour: 17, minute: 0 },
  { handler: "triggerShift2330Ist", label: "23:30_IST", hour: 23, minute: 30 }
];

/**
 * Dispatches GitHub Actions workflow via REST API (workflow_dispatch).
 *
 * @param {string} shiftLabel Shift identifier (e.g., "05:30_IST", "smoke_test")
 * @param {string} durationMinutes Duration in minutes (e.g., "12", "2")
 * @return {Object} Summary of dispatch result.
 */
function triggerGitHubShift(shiftLabel, durationMinutes) {
  const props = PropertiesService.getScriptProperties();
  const token = props.getProperty("GITHUB_PAT") || props.getProperty("GITHUB_TOKEN");
  const owner = props.getProperty("GITHUB_OWNER") || REPO_OWNER;
  const repo = props.getProperty("GITHUB_REPO") || REPO_NAME;

  if (!token) {
    throw new Error(
      "Missing Script Property: GITHUB_PAT or GITHUB_TOKEN must be set in Project Settings -> Script Properties."
    );
  }

  const label = shiftLabel || "manual_gas";
  const duration = String(durationMinutes || DEFAULT_SHIFT_DURATION);
  const url = `https://api.github.com/repos/${owner}/${repo}/actions/workflows/${WORKFLOW_FILE}/dispatches`;

  const payload = {
    ref: "main",
    inputs: {
      duration_minutes: duration,
      shift_name: label,
      shift_label: label
    }
  };

  const options = {
    method: "post",
    contentType: "application/json",
    headers: {
      "Authorization": `Bearer ${token}`,
      "Accept": "application/vnd.github.v3+json",
      "User-Agent": "Delta-1m-GAS-Dispatcher"
    },
    payload: JSON.stringify(payload),
    muteHttpExceptions: true
  };

  Logger.log(`Dispatching ${WORKFLOW_FILE} for shift=${label}, duration=${duration}m to ${owner}/${repo}`);
  const response = UrlFetchApp.fetch(url, options);
  const statusCode = response.getResponseCode();
  const responseText = response.getContentText();

  if (statusCode === 204) {
    Logger.log(`[OK] Dispatched shift=${label} (${duration}m) successfully (HTTP 204).`);
    return { success: true, status: 204, shift: label, duration_minutes: duration };
  }

  Logger.log(`[ERR] Dispatch failed: HTTP ${statusCode} - ${responseText}`);
  throw new Error(`GitHub API Error (${statusCode}): ${responseText}`);
}

/**
 * Live 2-minute smoke test runner for fast end-to-end verification.
 */
function testSmokeDispatch() {
  return triggerGitHubShift("smoke_test", DEFAULT_SMOKE_DURATION);
}

function testTwoMinuteSmokeRun() {
  return testSmokeDispatch();
}

/**
 * Individual Shift Handlers (Triggered by Apps Script Time-Driven Triggers)
 */
function triggerShift0530Ist() {
  return triggerGitHubShift("05:30_IST", DEFAULT_SHIFT_DURATION);
}

function triggerShift1130Ist() {
  return triggerGitHubShift("11:30_IST", DEFAULT_SHIFT_DURATION);
}

function triggerShift1700Ist() {
  return triggerGitHubShift("17:00_IST", DEFAULT_SHIFT_DURATION);
}

function triggerShift2330Ist() {
  return triggerGitHubShift("23:30_IST", DEFAULT_SHIFT_DURATION);
}

// Underscore aliases for flexible invocation
function triggerShift_0530() { return triggerShift0530Ist(); }
function triggerShift_1130() { return triggerShift1130Ist(); }
function triggerShift_1700() { return triggerShift1700Ist(); }
function triggerShift_2330() { return triggerShift2330Ist(); }

/**
 * Idempotently cleans up legacy triggers and sets up all 4 daily Asia/Kolkata triggers.
 * 05:30 IST, 11:30 IST, 17:00 IST, and 23:30 IST.
 */
function setupFourShiftTriggers() {
  const targetHandlers = [
    "triggerShift0530Ist",
    "triggerShift1130Ist",
    "triggerShift1700Ist",
    "triggerShift2330Ist",
    "triggerShift_0530",
    "triggerShift_1130",
    "triggerShift_1700",
    "triggerShift_2330",
    "triggerDeltaEveningRun",
    "testSmokeDispatch",
    "testTwoMinuteSmokeRun"
  ];

  const existingTriggers = ScriptApp.getProjectTriggers();
  existingTriggers.forEach(function(trigger) {
    const handler = trigger.getHandlerFunction();
    if (targetHandlers.indexOf(handler) !== -1 || handler.indexOf("trigger") !== -1) {
      Logger.log(`Deleting existing trigger: ${handler} (${trigger.getUniqueId()})`);
      ScriptApp.deleteTrigger(trigger);
    }
  });

  const createdTriggers = [];
  SHIFT_HANDLERS.forEach(function(shift) {
    const trig = ScriptApp.newTrigger(shift.handler)
      .timeBased()
      .everyDays(1)
      .atHour(shift.hour)
      .nearMinute(shift.minute)
      .inTimezone("Asia/Kolkata")
      .create();

    const trigInfo = {
      shift: shift.label,
      handler: shift.handler,
      time_ist: `${String(shift.hour).padStart(2, "0")}:${String(shift.minute).padStart(2, "0")}`,
      id: trig.getUniqueId()
    };
    Logger.log(`[OK] Registered trigger: ${shift.label} -> ${shift.handler} at ${trigInfo.time_ist} IST (ID: ${trigInfo.id})`);
    createdTriggers.push(trigInfo);
  });

  Logger.log(`[OK] Successfully configured all ${createdTriggers.length} daily IST triggers.`);
  return createdTriggers;
}

function setupFourIstTriggers() {
  return setupFourShiftTriggers();
}
