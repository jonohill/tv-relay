import { fetchChannels, logoImage } from "./channels.js";
import { init as initCode } from "./code.js";

const RETRY_DELAY_MS = 3000;
const MAX_FAILURES = 5;
const MEDIA_RECOVERY_INTERVAL_MS = 10_000;
// About 3 segments. On resume, the player must fetch the next segment before the
// playlist drops it, so loading stops while the paused position is this far from
// the playlist start.
const RESUME_MARGIN_S = 6;
const TICK_MS = 1000;
const LIVE_TOLERANCE_S = 6;
const CONTROLS_IDLE_MS = 3000;
const NATIVE_LIVE_DELAY_S = 10;
const AUDIO_ONLY_KEY = "audioOnly";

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
let loadStopped = false;
let dragging = false;
let pausedWindowStart = null;
let lastMediaRecovery = -Infinity;
let cast = null;
let casting = false;
let audioOnly = loadAudioOnly();

// Storage throws if the browser blocks site data.
function loadAudioOnly() {
  try {
    return localStorage.getItem(AUDIO_ONLY_KEY) === "true";
  } catch {
    return false;
  }
}

function saveAudioOnly() {
  try {
    localStorage.setItem(AUDIO_ONLY_KEY, String(audioOnly));
  } catch {
    // The choice still applies until the page closes.
  }
}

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
  for (const logo of [$("logo"), $("artwork-logo")]) {
    logo.append(logoImage(info, "", () => logo.remove()));
  }
}

class NoAudioError extends Error {
  userMessage = "This channel has no audio-only stream.";
}

/** Return a stream URL for the current mode. */
async function tune() {
  const wantsAudio = audioOnly;
  const response = await fetch(`/channels/${slug}/tune`, { method: "POST" });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  const { url, audio_url } = await response.json();
  if (!wantsAudio) return url;
  // Players don't all report the status that says the channel has no audio.
  const playlist = await fetch(new URL(audio_url).pathname);
  if (playlist.status === 404) throw new NoAudioError();
  return audio_url;
}

function stop() {
  attempt++;
  clearTimeout(retryTimer);
  loadStopped = false;
  dragging = false;
  hls?.destroy();
  hls = null;
}

async function start() {
  stop();
  if (casting) return;
  const current = attempt;
  showStatus("Tuning...");
  let url;
  try {
    // The configured base URL can differ from the address this page was opened on.
    url = new URL(await tune()).pathname;
  } catch (e) {
    if (current !== attempt) return;
    if (!(e instanceof NoAudioError)) {
      fail();
      return;
    }
    // Native HLS would otherwise keep playing the previous stream.
    video.removeAttribute("src");
    video.load();
    showStatus(e.userMessage, true);
    return;
  }
  if (current !== attempt) return;
  if (!useNativeHls && Hls.isSupported()) {
    // Makes video.seekable cover the playlist window, as native HLS does.
    hls = new Hls({ liveDurationInfinity: true });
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
  // Once loading stops, the known live position is out of date.
  if (loadStopped || position === null) {
    retry();
    return;
  }
  if (position > video.currentTime) video.currentTime = position;
  if (video.paused) play();
}

function seekRange() {
  const { seekable } = video;
  const end = livePosition();
  if (casting || loadStopped || !seekable.length || end === null) return null;
  const start = seekable.start(0);
  return end > start ? { start, end } : null;
}

function formatBehind(seconds) {
  const total = Math.round(seconds);
  return `-${Math.floor(total / 60)}:${String(total % 60).padStart(2, "0")}`;
}

function updateSeek() {
  const range = seekRange();
  $("seek-bar").hidden = range === null;
  if (!range) return;
  const seek = $("seek");
  if (!dragging) {
    seek.min = range.start;
    seek.max = range.end;
    seek.value = Math.min(video.currentTime, range.end);
  }
  const behind = range.end - Number(seek.value);
  $("behind").textContent = behind >= LIVE_TOLERANCE_S ? formatBehind(behind) : "";
}

function onSeekInput() {
  dragging = true;
  updateSeek();
}

function onSeekChange() {
  dragging = false;
  video.currentTime = Number($("seek").value);
  updateSeek();
}

function setToggle(button, isOn, label) {
  button.classList.toggle("is-on", isOn);
  button.ariaLabel = label;
  button.title = label;
}

function updateMode() {
  setToggle($("audio-only"), audioOnly, audioOnly ? "Show video" : "Audio only");
  $("artwork").hidden = !audioOnly;
  $("fullscreen").hidden = casting || audioOnly || !canFullscreen;
}

function toggleAudioOnly() {
  audioOnly = !audioOnly;
  saveAudioOnly();
  if (audioOnly && document.fullscreenElement) document.exitFullscreen();
  updateMode();
  retry();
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
  updateSeek();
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
  updateMode();
  updateControls();
}

// Polling keeps the channel's ffmpeg running, which is only worth it while the
// paused position can still be resumed.
// With hls.js, video.seekable also covers the buffer, which can reach back past
// the playlist.
function playlistStart() {
  if (hls) return hls.latestLevelDetails?.fragmentStart ?? null;
  const { seekable } = video;
  return seekable.length ? seekable.start(0) : null;
}

function stopLoadingIfExpired() {
  const windowStart = playlistStart();
  if (!video.paused || windowStart === null) {
    pausedWindowStart = null;
    return;
  }
  pausedWindowStart ??= windowStart;
  // The playlist start stays put until the playlist is full, and until then no
  // position leaves it.
  if (loadStopped || windowStart === pausedWindowStart) return;
  if (video.currentTime - windowStart > RESUME_MARGIN_S) return;
  loadStopped = true;
  hls?.stopLoad();
}

function tick() {
  updateSeek();
  stopLoadingIfExpired();
}

function onPlay() {
  if (loadStopped) start();
}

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
$("audio-only").addEventListener("click", toggleAudioOnly);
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
$("seek").addEventListener("input", onSeekInput);
$("seek").addEventListener("change", onSeekChange);
// A drag released at its starting value fires no change event.
for (const event of ["pointerup", "pointercancel", "blur"]) {
  $("seek").addEventListener(event, () => {
    dragging = false;
  });
}
// timeupdate stops while paused, but the playlist keeps moving.
setInterval(tick, TICK_MS);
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

updateMode();
initCode({ button: $("show-code"), slug, isAudioOnly: () => audioOnly });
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
