const SDK_URL =
  "https://www.gstatic.com/cv/js/sender/v1/cast_sender.js?loadCastFramework=1";
const LOOPBACK_HOSTS = new Set(["localhost", "127.0.0.1", "[::1]"]);

function loadSdk() {
  return new Promise((resolve) => {
    window.__onGCastApiAvailable = resolve;
    const script = document.createElement("script");
    script.src = SDK_URL;
    script.onerror = () => resolve(false);
    document.head.append(script);
  });
}

/**
 * Show `button` while Cast devices are available, and play the channel on the
 * receiver while a session is connected. Does nothing if the browser can't cast.
 *
 * `channel` resolves to the channel's details or undefined. `tune` resolves to
 * an absolute stream URL, or rejects with an error that can have a `userMessage`
 * to show. `onChange` receives the controller whenever any of
 * its getters can have changed.
 */
export async function init({ button, slug, channel, tune, onChange }) {
  if (!(await loadSdk())) return;
  const { framework } = window.cast;
  const { media } = chrome.cast;
  const context = framework.CastContext.getInstance();
  context.setOptions({
    receiverApplicationId: media.DEFAULT_MEDIA_RECEIVER_APP_ID,
    autoJoinPolicy: chrome.cast.AutoJoinPolicy.ORIGIN_SCOPED,
  });
  const player = new framework.RemotePlayer();
  const remote = new framework.RemotePlayerController(player);
  let attempt = 0;
  let loading = false;
  let error = "";

  const deviceName = () =>
    context.getCurrentSession()?.getCastDevice().friendlyName ?? "the Cast device";

  async function mediaInfo(url) {
    const info = new media.MediaInfo(url, "application/x-mpegurl");
    info.streamType = media.StreamType.LIVE;
    info.hlsSegmentFormat = media.HlsSegmentFormat.TS;
    info.customData = { slug };
    info.metadata = new media.GenericMediaMetadata();
    const details = await channel.catch(() => undefined);
    info.metadata.title = details?.name ?? slug;
    if (details?.logo) info.metadata.images = [new chrome.cast.Image(details.logo)];
    return info;
  }

  async function load() {
    const current = ++attempt;
    const fail = (message) => {
      if (current !== attempt) return;
      loading = false;
      error = message;
      changed();
    };
    loading = true;
    error = "";
    changed();
    let info;
    try {
      info = await mediaInfo(await tune());
    } catch (e) {
      return fail(e.userMessage ?? "Couldn't tune this channel.");
    }
    const { host, hostname } = new URL(info.contentId);
    if (LOOPBACK_HOSTS.has(hostname)) {
      return fail(
        `${deviceName()} can't reach ${host}. Set TV_RELAY_BASE_URL to the server's LAN address.`,
      );
    }
    const session = context.getCurrentSession();
    if (current !== attempt || !session) return;
    try {
      // Depending on the SDK version, failure rejects or resolves to an error code.
      if (await session.loadMedia(new media.LoadRequest(info))) throw new Error();
    } catch {
      return fail(`${deviceName()} couldn't play this channel.`);
    }
    if (current !== attempt) return;
    loading = false;
    const mediaSession = session.getMediaSession();
    mediaSession?.addUpdateListener((isAlive) => {
      if (!isAlive && mediaSession.idleReason === media.IdleReason.ERROR) {
        fail(`${deviceName()} stopped playing this channel.`);
      }
    });
    changed();
  }

  const controller = {
    get active() {
      return context.getCurrentSession() !== null;
    },
    get paused() {
      return (
        !loading &&
        (!player.isMediaLoaded ||
          player.isPaused ||
          player.playerState === media.PlayerState.IDLE)
      );
    },
    get muted() {
      return player.isMuted;
    },
    get live() {
      return player.playerState === media.PlayerState.PLAYING;
    },
    get failed() {
      return error !== "";
    },
    get status() {
      if (error) return error;
      if (loading || player.playerState === media.PlayerState.BUFFERING) {
        return `Loading on ${deviceName()}...`;
      }
      return `Casting to ${deviceName()}`;
    },
    play: load,
    // A paused receiver stops polling, so its session's segments can be gone by
    // the time it resumes. Stopping makes play tune again at live instead.
    pause() {
      attempt++;
      loading = false;
      remote.stop();
      changed();
    },
    toggleMute() {
      remote.muteOrUnmute();
    },
  };
  const changed = () => onChange(controller);

  function updateButton() {
    const state = context.getCastState();
    button.hidden = state === framework.CastState.NO_DEVICES_AVAILABLE;
    button.classList.toggle("is-on", state === framework.CastState.CONNECTED);
  }

  context.addEventListener(framework.CastContextEventType.CAST_STATE_CHANGED, updateButton);
  context.addEventListener(framework.CastContextEventType.SESSION_STATE_CHANGED, (e) => {
    const { SessionState } = framework;
    if (e.sessionState === SessionState.SESSION_STARTED) {
      load();
    } else if (e.sessionState === SessionState.SESSION_RESUMED) {
      if (e.session.getMediaSession()?.media.customData?.slug !== slug) load();
    } else if (e.sessionState === SessionState.SESSION_ENDED) {
      attempt++;
      loading = false;
      error = "";
    }
    changed();
  });
  remote.addEventListener(framework.RemotePlayerEventType.ANY_CHANGE, changed);
  button.addEventListener("click", () => context.requestSession().catch(() => {}));
  updateButton();
}
