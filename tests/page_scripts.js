// Runs the pages' own scripts on stand-ins for the browser, and prints what they did as JSON. Started by test_page_scripts.py.
// Usage: node page_scripts.js claude-dashboard.html phone-remote/index.html
"use strict";
const fs = require("fs"), vm = require("vm");
const [dashboard, remote] = process.argv.slice(2).map((p) => fs.readFileSync(p, "utf8"));
const settle = () => new Promise((resolve) => setImmediate(resolve));

function element() {
  return {
    textContent: "", value: "", disabled: false, style: {}, dataset: {}, scrollTop: 0, scrollHeight: 0, children: [], markup: "", on: {},
    classList: {add() {}, remove() {}},
    get innerHTML() { return this.markup + this.textContent + this.children.map((child) => child.textContent).join(""); },
    set innerHTML(html) { this.markup = html; this.children = []; },
    appendChild(child) { this.children.push(child); return child; },
    addEventListener(name, handler) { this.on[name] = handler; },
    setPointerCapture() {}, focus() {},
  };
}
function elements() {
  const all = {};
  return (id) => all[id] || (all[id] = element());
}

/* the Echo's Claude page: the whole script, with every request kept so that a test can answer it or let it time out */
async function dashboardPage() {
  const $ = elements(), requests = [], timers = new Map();
  let timer = 0, recorders = 0;
  class Request {
    open(method, url) { this.url = url; }
    setRequestHeader() {}
    send() { requests.push(this); }
    answer(body) { this.status = 200; this.responseText = JSON.stringify(body); this.onload(); }
    timeOut() { if (this.ontimeout) this.ontimeout(); }
  }
  class Recorder {
    constructor() { this.state = "inactive"; recorders++; }
    start() { this.state = "recording"; }
    stop() { this.state = "inactive"; }
  }
  const page = {
    console, Date, JSON, Math, Uint8Array, XMLHttpRequest: Request, MediaRecorder: Recorder,
    navigator: {mediaDevices: {getUserMedia: async () => ({getTracks: () => []})}},
    location: {hostname: "echo", protocol: "http:"}, innerWidth: 960,
    document: {getElementById: $, addEventListener() {}, createElement: element, createTextNode: (text) => ({textContent: text})},
    setInterval() {}, clearTimeout: (id) => timers.delete(id),
    setTimeout: (run, ms) => { timers.set(++timer, {run, ms}); return timer; },
  };
  page.window = page;
  const script = [...dashboard.matchAll(/<script>([\s\S]*?)<\/script>/g)].map((m) => m[1]).find((s) => s.includes("function sendCommand"));
  vm.runInNewContext(script, page);
  const last = (path) => requests.filter((r) => r.url.endsWith(path)).pop();
  const out = {};

  last("/api/sessions").answer([{name: "kitchen", status: "busy", startedAt: Date.now()}]);
  out.listed = $("session-list").innerHTML.includes("kitchen");
  last("/api/sessions").answer([]);
  out.stillListed = $("session-list").innerHTML.includes("kitchen");
  out.note = $("session-list").children.includes($("no-sessions")) ? $("no-sessions").textContent : null;

  $("text-input").value = "why is the sky blue";
  page.sendCommand();
  out.sendDisabledWhileWaiting = $("send-btn").disabled;
  last("/api/command").timeOut();
  out.sendDisabledAfterTimeout = $("send-btn").disabled;
  out.answerAfterTimeout = $("output-body").textContent;

  page.toggleMic(); await settle();      // the first recording, stopped by hand
  page.toggleMic(); await settle();
  page.toggleMic(); await settle();      // the second one: only its own 10 s limit may be left
  out.recordings = recorders;
  out.limitsLeft = [...timers.values()].filter((t) => t.ms === 10000).length;
  return out;
}

/* the phone remote: only the parts under test, cut at the comments that head them */
function part(from, to) {
  const start = remote.indexOf(from), end = remote.indexOf(to, start);
  if (start < 0 || end < 0) throw new Error("not found in the phone remote: " + from);
  return remote.slice(start, end);
}

async function intercom({letGoEarly}) {
  const $ = elements();
  let tracksStopped = 0, closed = 0, soundReady;
  class AudioContext {
    constructor() { this.state = "suspended"; this.sampleRate = 16000; this.destination = {}; }
    resume() { return new Promise((resolve) => { soundReady = () => { this.state = "running"; resolve(); }; }); }
    createMediaStreamSource() { return {connect() {}, disconnect() {}}; }
    createScriptProcessor() { return {connect() {}, disconnect() {}}; }
    async close() { closed++; }
  }
  const page = {
    $, AudioContext, console, Date, Math, Float32Array, Int16Array, grant: "grant", buzz() {}, setTimeout() {}, clearTimeout() {}, setInterval() {}, clearInterval() {},
    navigator: {mediaDevices: {getUserMedia: async () => ({getTracks: () => [{stop() { tracksStopped++; }}]})}},
  };
  page.window = page;
  vm.runInNewContext(part("/* intercom: hold to speak, let go to play it", "/* fullscreen camera:") + "\nvar recording = () => !!icRec;", page);
  $("icbtn").on.pointerdown({preventDefault() {}, button: 0, pointerId: 1});
  await settle();
  if (letGoEarly) $("icbtn").on.pointerup({});
  soundReady();
  await settle();
  return {recording: page.recording(), state: $("ic").dataset.state, tracksStopped, closed};
}

async function typedWhileWaiting(next) {
  const $ = elements();
  let answer;
  const page = {$, buzz() {}, talkState() {}, say() {}, post: () => new Promise((resolve) => { answer = resolve; })};
  vm.runInNewContext(part('$("tform").addEventListener("submit"', '$("quick").addEventListener'), page);
  $("tin").value = "first";
  $("tform").on.submit({preventDefault() {}});
  if (next) $("tin").value = next;
  answer({reply: "ok"});
  await settle();
  return $("tin").value;
}

(async () => {
  console.log(JSON.stringify({
    dashboard: await dashboardPage(),
    held: await intercom({letGoEarly: false}),
    letGoEarly: await intercom({letGoEarly: true}),
    boxAfterSending: await typedWhileWaiting(""),
    boxAfterTypingMore: await typedWhileWaiting("second"),
  }));
})();
