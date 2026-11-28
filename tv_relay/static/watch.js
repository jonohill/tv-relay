import { fetchChannels, logoImage } from "./channels.js";

const RETRY_DELAY_MS = 3000;
const MAX_FAILURES = 5;
const MEDIA_RECOVERY_INTERVAL_MS = 10_000;
// Must be shorter than the playlist, or the next segment is gone on resume.
const MAX_RESUMABLE_PAUSE_MS = 20_000;
const LIVE_TOLERANCE_S = 6;
const CONTROLS_IDLE_MS = 3000;
const NATIVE_LIVE_DELAY_S = 10;

const Hls = window.Hls;
const slug = location.pathname.split("/").pop();
const $ = (id) => document.getElementById(id);
const video = $("video");
const stage = $("stage");
const hasAirPlay = "WebKitPlaybackTargetAvailabilityEvent" in window;
// Safari also supports hls.js, but AirPlay can only send a URL source, not MSE.
const useNativeHls =
  hasAirPlay && video.canPlayType("application/vnd.apple.mpegurl") !== "";
const canFullscreen = Boolean(stage.requestFullscreen || video.webkitEnterFullscreen);
const channel = fetchChannels().then((all) => all.find((c) => c.slug === slug));

let hls = null;
let attempt = 0;
let failures = 0;
let retryTimer;
let idleTimer;
let suppressClick = false;
let pausedAt = null;
let lastMediaRecovery = -Infinity;
let cast = null;
let casting = false;

function showStatus(text, canRetry = false) {
  $("overlay").hidden = !text;
  $("status").textContent = text;
  $("retry").hidden = !canRetry;
}

async function showChannel() {
  const info = await channel;
  if (!info) return;
  document.title = info.name;
  $("name").textContent = info.name;
  const logo = $("logo");
  logo.append(logoImage(info, "", () => logo.remove()));
}

async function tune() {
  const response = await fetch(`/channels/${slug}/tune`, { method: "POST" });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return (await response.json()).url;
}

function stop() {
  attempt++;
  clearTimeout(retryTimer);
  hls?.destroy();
  hls = null;
}

async function start() {
  stop();
  if (casting) return;
  const current = attempt;
  pausedAt = null;
  showStatus("Tuning...");
  let url;
  try {
    // The configured base URL can differ from the address this page was opened on.
    url = new URL(await tune()).pathname;
  } catch {
    if (current === attempt) fail();
    return;
  }
  if (current !== attempt) return;
  if (!useNativeHls && Hls.isSupported()) {
    hls = new Hls();
    hls.on(Hls.Events.ERROR, onHlsError);
    hls.loadSource(url);
    hls.attachMedia(video);
  } else {
    video.src = url;
  }
  await play();
}

async function play() {
  try {
    await video.play();
  } catch (e) {
    if (e.name !== "NotAllowedError") return;
    // Browsers block autoplay with sound until the user interacts with the site.
    video.muted = true;
    video.play().catch((e) => {
      if (e.name === "NotAllowedError") showStatus("");
    });
  }
}

function fail() {
  stop();
  failures++;
  if (failures >= MAX_FAILURES) {
    showStatus("This channel is unavailable.", true);
    return;
  }
  showStatus("Reconnecting...");
  retryTimer = setTimeout(start, RETRY_DELAY_MS);
}

function retry() {
  failures = 0;
  if (casting) cast.play();
  else start();
}

function onHlsError(_event, data) {
  if (!data.fatal) return;
  if (data.response?.code === 502) {
    stop();
    showStatus("This channel is unavailable.", true);
    return;
  }
  const sinceRecovery = performance.now() - lastMediaRecovery;
  if (
    data.type === Hls.ErrorTypes.MEDIA_ERROR &&
    sinceRecovery > MEDIA_RECOVERY_INTERVAL_MS
  ) {
    lastMediaRecovery = performance.now();
    hls.recoverMediaError();
    play();
    return;
  }
  fail();
}

function livePosition() {
  if (hls) return hls.liveSyncPosition;
  const { seekable } = video;
  if (!seekable.length) return null;
  return seekable.end(seekable.length - 1) - NATIVE_LIVE_DELAY_S;
}

function goLive() {
  if (casting) {
    cast.play();
    return;
  }
  const position = livePosition();
  // Loading stops while paused, so the known live position is out of date.
  if (video.paused || position === null) {
    retry();
  } else if (position > video.currentTime) {
    video.currentTime = position;
  }
}

function setToggle(button, isOn, label) {
  button.classList.toggle("is-on", isOn);
  button.ariaLabel = label;
  button.title = label;
}

function toggleFullscreen() {
  if (document.fullscreenElement) {
    document.exitFullscreen();
  } else if (stage.requestFullscreen) {
    stage.requestFullscreen().catch(() => {});
  } else if (video.readyState >= HTMLMediaElement.HAVE_METADATA) {
    // iPhone Safari can only make the video itself full screen.
    video.webkitEnterFullscreen();
  }
}

function wakeControls() {
  clearTimeout(idleTimer);
  stage.classList.remove("is-idle");
  if (!document.fullscreenElement) return;
  idleTimer = setTimeout(() => stage.classList.add("is-idle"), CONTROLS_IDLE_MS);
}

function isLive() {
  if (casting) return cast.live;
  const position = livePosition();
  return (
    !video.paused &&
    position !== null &&
    position - video.currentTime < LIVE_TOLERANCE_S
  );
}

function updateControls() {
  const paused = casting ? cast.paused : video.paused;
  const muted = casting ? cast.muted : video.muted;
  setToggle($("pause"), !paused, paused ? "Play" : "Pause");
  setToggle($("mute"), muted, muted ? "Unmute" : "Mute");
  const live = isLive();
  $("live").classList.toggle("is-live", live);
  $("live").textContent = live ? "Live" : "Go live";
}

function onCastChange(controller) {
  cast = controller;
  if (cast.active) {
    if (!casting) {
      casting = true;
      stop();
    }
    showStatus(cast.status, cast.failed);
  } else if (casting) {
    casting = false;
    failures = 0;
    start();
  }
  $("fullscreen").hidden = casting || !canFullscreen;
  updateControls();
}

function onPause() {
  if (!video.paused) return;
  pausedAt = performance.now();
  // Polling would keep the channel's ffmpeg running.
  hls?.stopLoad();
}

function onPlay() {
  if (pausedAt === null) return;
  const elapsed = performance.now() - pausedAt;
  pausedAt = null;
  if (elapsed > MAX_RESUMABLE_PAUSE_MS || (hls && !hls.levels.length)) {
    start();
  } else {
    hls?.startLoad();
  }
}

video.addEventListener("pause", onPause);
video.addEventListener("play", onPlay);
video.addEventListener("playing", () => {
  failures = 0;
  showStatus("");
});
video.addEventListener("waiting", () => {
  if (!video.paused) showStatus("Buffering...");
});
video.addEventListener("error", () => {
  if (!hls && video.hasAttribute("src")) fail();
});
for (const event of ["play", "pause", "volumechange", "timeupdate", "emptied"]) {
  video.addEventListener(event, updateControls);
}

$("pause").addEventListener("click", () => {
  if (!$("retry").hidden) retry();
  else if (casting && cast.paused) cast.play();
  else if (casting) cast.pause();
  else if (video.paused) play();
  else video.pause();
});
$("mute").addEventListener("click", () => {
  if (casting) cast.toggleMute();
  else video.muted = !video.muted;
});
$("fullscreen").hidden = !canFullscreen;
$("fullscreen").addEventListener("click", toggleFullscreen);
document.addEventListener("fullscreenchange", () => {
  wakeControls();
  const isOn = document.fullscreenElement !== null;
  setToggle($("fullscreen"), isOn, isOn ? "Exit full screen" : "Full screen");
});
if (hasAirPlay) {
  video.addEventListener("webkitplaybacktargetavailabilitychanged", (e) => {
    $("airplay").hidden = e.availability !== "available";
  });
  video.addEventListener("webkitcurrentplaybacktargetiswirelesschanged", () => {
    $("airplay").classList.toggle("is-on", video.webkitCurrentPlaybackTargetIsWireless);
  });
  $("airplay").addEventListener("click", () => video.webkitShowPlaybackTargetPicker());
}
$("live").addEventListener("click", goLive);
$("retry").addEventListener("click", retry);
stage.addEventListener("pointermove", wakeControls);
stage.addEventListener("keydown", wakeControls);
stage.addEventListener(
  "pointerdown",
  (e) => {
    // A tap that reveals the controls must not press the button under it.
    suppressClick = e.pointerType !== "mouse" && stage.classList.contains("is-idle");
    wakeControls();
  },
  true,
);
stage.addEventListener(
  "click",
  (e) => {
    // Keyboard clicks have no preceding pointerdown to reset the flag.
    if (suppressClick && e.detail !== 0) e.stopPropagation();
    suppressClick = false;
  },
  true,
);
window.addEventListener("pageshow", (e) => {
  if (e.persisted) start();
});

showChannel().catch(() => {});
start();
// The Cast sender SDK only works in Chrome on a secure origin.
if (window.chrome && window.isSecureContext) {
  import("./cast.js")
    .then((module) =>
      module.init({ button: $("cast"), slug, channel, tune, onChange: onCastChange }),
    )
    .catch(() => {});
}
