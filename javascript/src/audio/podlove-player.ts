// podlove-player.ts
declare global {
  var podlovePlayer:
    | ((playerTarget: HTMLElement | string, url: string, configUrl: string) => void)
    | undefined;
  interface HTMLElementTagNameMap {
    "podlove-player": PodlovePlayerElement;
  }
}

let embedScriptPromise: Promise<void> | null = null;
let pageLoadPromise: Promise<void> | null = null;
let sharedObserver: IntersectionObserver | null = null;
let playerInstanceCounter = 0;

const IDLE_CALLBACK_TIMEOUT_MS = 200;
const OBSERVER_ROOT_MARGIN = "200px 0px";
const CLICK_TO_LOAD_ATTR = "data-load-mode";
const CLICK_TO_LOAD_VALUE = "click";
// A page in another language hands its translations over as JSON in `data-texts`.
// Keys and English texts are those of `PODLOVE_LOADER_TEXTS` in `src/cast/player_texts.py`.
const ENGLISH_TEXTS = {
  load: "Load player",
  loadLabel: "Load audio player",
  loading: "Loading player...",
  retry: "Try again",
  loadError: "Unable to load the audio player. Please try again.",
  missingEmbed: "Unable to load the audio player because no Podlove embed script is configured.",
};

const EMBED_SCRIPT_ATTR = "data-podlove-embed";
const EMBED_SCRIPT_LOADED_ATTR = "data-podlove-embed-loaded";
const EMBED_SCRIPT_FAILED_ATTR = "data-podlove-embed-failed";
const PLAYER_STYLE_ID = "podlove-player-styles";
const COLOR_SCHEME_PARAM = "color_scheme";
const DARK_LOADING_BG = "#1e293b";
const LIGHT_LOADING_BG = "#ffffff";

function waitForPageLoad(): Promise<void> {
  if (document.readyState === "complete") {
    return Promise.resolve();
  }

  if (!pageLoadPromise) {
    pageLoadPromise = new Promise((resolve) => {
      window.addEventListener("load", () => resolve(), { once: true });
    });
  }

  return pageLoadPromise;
}

function getSharedObserver(): IntersectionObserver {
  if (!sharedObserver) {
    sharedObserver = new IntersectionObserver(
      (entries, observer) => {
        entries.forEach((entry) => {
          if (!entry.isIntersecting) {
            return;
          }

          const target = entry.target;
          if (target instanceof PodlovePlayerElement && target.isCurrentObservation(observer)) {
            observer.unobserve(target);
            target.observer = null;
            target.scheduleInitialize();
          }
        });
      },
      { rootMargin: OBSERVER_ROOT_MARGIN }
    );
  }

  return sharedObserver;
}

function loadEmbedScript(embedUrl: string): Promise<void> {
  if (typeof podlovePlayer === "function") {
    return Promise.resolve();
  }

  if (embedScriptPromise) {
    return embedScriptPromise;
  }

  embedScriptPromise = new Promise<void>((resolve, reject) => {
    let existing = document.querySelector<HTMLScriptElement>(`script[${EMBED_SCRIPT_ATTR}]`);
    if (existing?.getAttribute(EMBED_SCRIPT_FAILED_ATTR) === "true") {
      existing.remove();
      existing = null;
    }

    const script = existing ?? document.createElement("script");
    const fail = (message: string) => {
      script.setAttribute(EMBED_SCRIPT_FAILED_ATTR, "true");
      script.remove();
      reject(new Error(message));
    };
    const onLoad = () => {
      script.removeEventListener("error", onError);
      if (typeof podlovePlayer !== "function") {
        fail("Podlove embed script did not install an initializer");
        return;
      }
      script.setAttribute(EMBED_SCRIPT_LOADED_ATTR, "true");
      resolve();
    };
    const onError = () => {
      script.removeEventListener("load", onLoad);
      fail("Failed to load Podlove embed script");
    };

    if (script.getAttribute(EMBED_SCRIPT_LOADED_ATTR) === "true") {
      onLoad();
      return;
    }

    script.addEventListener("load", onLoad, { once: true });
    script.addEventListener("error", onError, { once: true });
    if (!existing) {
      script.src = embedUrl;
      script.async = true;
      script.setAttribute(EMBED_SCRIPT_ATTR, "true");
      document.head.appendChild(script);
    }
  }).finally(() => {
    embedScriptPromise = null;
  });

  return embedScriptPromise;
}

function scheduleIdle(callback: () => void): number {
  if (typeof window.requestIdleCallback === "function") {
    return window.requestIdleCallback(() => callback(), { timeout: IDLE_CALLBACK_TIMEOUT_MS });
  }

  return window.setTimeout(() => callback(), 0);
}

function cancelIdle(handle: number): void {
  if (typeof window.cancelIdleCallback === "function") {
    window.cancelIdleCallback(handle);
    return;
  }

  window.clearTimeout(handle);
}

function getConfiguredTheme(): string | null {
  const configuredTheme =
    document.documentElement.getAttribute("data-bs-theme") ||
    document.documentElement.getAttribute("data-theme") ||
    document.body?.getAttribute("data-bs-theme") ||
    document.body?.getAttribute("data-theme");
  if (configuredTheme === "light" || configuredTheme === "dark") {
    return configuredTheme;
  }
  return null;
}

function isDarkModeActive(): boolean {
  const configuredTheme = getConfiguredTheme();
  if (configuredTheme) {
    return configuredTheme === "dark";
  }
  if (typeof window.matchMedia !== "function") {
    return false;
  }
  return window.matchMedia("(prefers-color-scheme: dark)").matches;
}

function appendDarkColorScheme(configUrl: string): string {
  if (!isDarkModeActive()) {
    return configUrl;
  }

  const hashIndex = configUrl.indexOf("#");
  const base = hashIndex === -1 ? configUrl : configUrl.slice(0, hashIndex);
  const hash = hashIndex === -1 ? "" : configUrl.slice(hashIndex);
  const queryIndex = base.indexOf("?");
  const path = queryIndex === -1 ? base : base.slice(0, queryIndex);
  const query = queryIndex === -1 ? "" : base.slice(queryIndex + 1);
  const params = new URLSearchParams(query);
  if (params.has(COLOR_SCHEME_PARAM)) {
    return configUrl;
  }
  params.set(COLOR_SCHEME_PARAM, "dark");
  const nextQuery = params.toString();
  return nextQuery ? `${path}?${nextQuery}${hash}` : `${path}${hash}`;
}

export class PodlovePlayerElement extends HTMLElement {
  observer: IntersectionObserver | null;
  private connectionGeneration = 0;
  isInitialized: boolean;
  isScheduled: boolean;
  idleHandle: number | null;
  loadButton: HTMLButtonElement | null;
  clickHandler: (() => void) | null;
  errorMessage: HTMLParagraphElement | null;
  playerDiv: HTMLDivElement | null;
  private texts = ENGLISH_TEXTS;

  constructor() {
    super();
    this.observer = null;
    this.isInitialized = false;
    this.isScheduled = false;
    this.idleHandle = null;
    this.loadButton = null;
    this.clickHandler = null;
    this.errorMessage = null;
    this.playerDiv = null;
  }

  connectedCallback() {
    const generation = ++this.connectionGeneration;
    const clickToLoad = this.shouldClickToLoad();
    try {
      this.texts = Object.assign({}, ENGLISH_TEXTS, JSON.parse(this.getAttribute("data-texts") || "{}"));
    } catch {
      // English stays readable.
    }
    this.renderPlaceholder(clickToLoad);
    if (clickToLoad) {
      this.setupClickToLoad();
      return;
    }
    if (document.readyState === "complete") {
      this.observeElement();
      return;
    }

    waitForPageLoad().then(() => {
      if (this.isConnected && this.connectionGeneration === generation) {
        this.observeElement();
      }
    });
  }

  disconnectedCallback() {
    if (this.observer) {
      this.observer.unobserve(this);
      if (this.observer === sharedObserver) {
        // Entries already queued for this element still reach the old instance;
        // a later observe() uses a fresh one so they cannot match the new connection.
        sharedObserver = null;
      }
      this.observer = null;
    }

    if (this.loadButton && this.clickHandler) {
      this.loadButton.removeEventListener("click", this.clickHandler);
    }

    if (this.idleHandle !== null) {
      cancelIdle(this.idleHandle);
      this.idleHandle = null;
      this.isScheduled = false;
      if (this.loadButton) {
        this.loadButton.disabled = false;
        this.loadButton.textContent = this.texts.load;
      }
    }
  }

  shouldClickToLoad(): boolean {
    return this.getAttribute(CLICK_TO_LOAD_ATTR) === CLICK_TO_LOAD_VALUE;
  }

  renderPlaceholder(clickToLoad: boolean) {
    if (this.querySelector('.podlove-player-container')) {
      return;
    }

    if (!document.getElementById(PLAYER_STYLE_ID)) {
      const style = document.createElement('style');
      style.id = PLAYER_STYLE_ID;
      style.textContent = `
        podlove-player .podlove-player-container {
          width: 100%;
          max-width: 936px;
          min-height: 300px;
          margin: 0 auto;
          background-color: ${LIGHT_LOADING_BG};
        }
        @media (max-width: 768px) {
          podlove-player .podlove-player-container {
            max-width: 366px;
            min-height: 500px;
          }
        }
        podlove-player .podlove-player-click-to-load {
          display: flex;
          flex-direction: column;
          gap: 0.8rem;
          align-items: center;
          justify-content: center;
          background: #f6f6f6;
          border: 1px solid #e3e3e3;
          border-radius: 8px;
        }
        podlove-player .podlove-player-button {
          appearance: none;
          border: 1px solid #1a1a1a;
          background: #1a1a1a;
          color: #ffffff;
          border-radius: 999px;
          font-size: 0.95rem;
          padding: 0.6rem 1.4rem;
          cursor: pointer;
        }
        podlove-player .podlove-player-button:focus-visible {
          outline: 3px solid #6aa5ff;
          outline-offset: 3px;
        }
        podlove-player .podlove-player-button:disabled {
          opacity: 0.7;
          cursor: progress;
        }
        podlove-player .podlove-player-error {
          margin: 1.2rem;
          color: #b42318;
          font-size: 0.95rem;
          text-align: center;
        }
        podlove-player .podlove-player-container iframe {
          width: 100%;
          height: 100%;
          border: none;
          background-color: ${LIGHT_LOADING_BG};
        }
        @media (prefers-color-scheme: dark) {
          podlove-player .podlove-player-container {
            background-color: ${DARK_LOADING_BG};
          }
          podlove-player .podlove-player-container iframe {
            background-color: ${DARK_LOADING_BG};
            color-scheme: dark;
          }
        }
        html[data-bs-theme="dark"] podlove-player .podlove-player-container,
        html[data-theme="dark"] podlove-player .podlove-player-container,
        body[data-bs-theme="dark"] podlove-player .podlove-player-container,
        body[data-theme="dark"] podlove-player .podlove-player-container {
          background-color: ${DARK_LOADING_BG};
        }
        html[data-bs-theme="dark"] podlove-player .podlove-player-container iframe,
        html[data-theme="dark"] podlove-player .podlove-player-container iframe,
        body[data-bs-theme="dark"] podlove-player .podlove-player-container iframe,
        body[data-theme="dark"] podlove-player .podlove-player-container iframe {
          background-color: ${DARK_LOADING_BG};
          color-scheme: dark;
        }
        html[data-bs-theme="light"] podlove-player .podlove-player-container iframe,
        html[data-theme="light"] podlove-player .podlove-player-container iframe,
        body[data-bs-theme="light"] podlove-player .podlove-player-container iframe,
        body[data-theme="light"] podlove-player .podlove-player-container iframe {
          background-color: ${LIGHT_LOADING_BG};
          color-scheme: light;
        }
        html[data-bs-theme="light"] podlove-player .podlove-player-container,
        html[data-theme="light"] podlove-player .podlove-player-container,
        body[data-bs-theme="light"] podlove-player .podlove-player-container,
        body[data-theme="light"] podlove-player .podlove-player-container {
          background-color: ${LIGHT_LOADING_BG};
        }
      `;
      document.head.appendChild(style);
    }

    // Reserve space to prevent layout shifts
    const container = document.createElement('div');
    container.classList.add('podlove-player-container');
    if (clickToLoad) {
      container.classList.add('podlove-player-click-to-load');
    }

    this.appendChild(container);

    const errorMessage = document.createElement("p");
    errorMessage.classList.add("podlove-player-error");
    errorMessage.hidden = true;
    errorMessage.setAttribute("role", "alert");
    errorMessage.textContent = this.texts.loadError;
    container.appendChild(errorMessage);
    this.errorMessage = errorMessage;

    if (clickToLoad) {
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = this.texts.load;
      button.classList.add("podlove-player-button");
      button.setAttribute("aria-label", this.texts.loadLabel);
      container.appendChild(button);
      this.loadButton = button;
    }
  }

  observeElement() {
    this.observer = getSharedObserver();
    this.observer.observe(this);
  }

  isCurrentObservation(observer: IntersectionObserver): boolean {
    // A disconnect retires the shared observer, so entries queued for an earlier
    // connection arrive through an observer this element no longer uses. Entry
    // timestamps are frame times, not observe() times, and cannot tell them apart.
    return this.isConnected && this.observer === observer;
  }

  setupClickToLoad() {
    if (!this.loadButton) {
      return;
    }

    this.clickHandler = () => {
      this.clearError();
      if (this.loadButton) {
        this.loadButton.disabled = true;
        this.loadButton.textContent = this.texts.loading;
      }
      this.scheduleInitialize();
    };

    this.loadButton.addEventListener("click", this.clickHandler);
  }

  scheduleInitialize() {
    if (this.isInitialized || this.isScheduled) {
      return;
    }

    this.isScheduled = true;
    this.idleHandle = scheduleIdle(() => {
      this.idleHandle = null;
      this.isScheduled = false;
      this.initializePlayer();
    });
  }

  initializePlayer() {
    if (this.isInitialized) {
      return;
    }

    const container = this.querySelector('.podlove-player-container');
    if (!container) {
      return;
    }

    const url = this.getAttribute('data-url');
    if (!url) {
      return;
    }

    let audioId = this.getAttribute('id');
    if (!audioId) {
      audioId = `podlove-player-${Date.now()}`;
      this.setAttribute('id', audioId);
    }
    if (!this.dataset.playerInstanceId) {
      playerInstanceCounter += 1;
      this.dataset.playerInstanceId = String(playerInstanceCounter);
    }
    const playerId = `${audioId}-player-${this.dataset.playerInstanceId}`;

    this.isInitialized = true;
    this.clearError();

    const configUrl = appendDarkColorScheme(this.getAttribute('data-config') || '/api/audios/player_config/');
    const podloveTemplate = this.getAttribute('data-template');
    let embedUrl = this.getAttribute('data-embed');

    // If host is localhost use local embed url
    const { hostname, port } = window.location;
    const initialize = () => {
      if (typeof podlovePlayer !== "function") {
        this.handleLoadError();
        return;
      }

      const placeholderNodes = new Set(container.childNodes);
      const playerDiv = this.getOrCreatePlayerDiv(container, playerId, podloveTemplate);
      try {
        podlovePlayer(playerDiv, url, configUrl);
      } catch {
        playerDiv.remove();
        this.playerDiv = null;
        for (const node of Array.from(container.childNodes)) {
          if (!placeholderNodes.has(node)) {
            node.remove();
          }
        }
        this.handleLoadError();
        return;
      }
      this.finalizeLoad(container);
    };

    if (typeof podlovePlayer === "function") {
      initialize();
      return;
    }

    if (!embedUrl) {
      this.handleLoadError(this.texts.missingEmbed);
      return;
    }

    // If in dev mode on localhost and embedUrl starts with a slash, use the local embedUrl
    // otherwise the vite url 5173 will be used -> which will not work
    if (hostname === "localhost" && embedUrl.startsWith("/")) {
      embedUrl = `http://localhost:${port}${embedUrl}`;
    }

    loadEmbedScript(embedUrl).then(initialize, () => this.handleLoadError());
  }

  getOrCreatePlayerDiv(container: Element, audioId: string, podloveTemplate: string | null) {
    if (!this.playerDiv) {
      this.playerDiv = document.createElement("div");
      this.playerDiv.classList.add("podlove-player-host");
    }

    if (!container.contains(this.playerDiv)) {
      container.appendChild(this.playerDiv);
    }

    this.playerDiv.id = audioId;

    if (podloveTemplate !== null) {
      this.playerDiv.setAttribute("data-template", podloveTemplate);
    } else {
      this.playerDiv.removeAttribute("data-template");
    }

    return this.playerDiv;
  }

  finalizeLoad(container: Element) {
    if (container instanceof HTMLElement) {
      // Keep reserved space while loading, then release it once the player is ready.
      container.style.minHeight = "auto";
    }
    // Some consumers reserve space on the custom element itself.
    this.style.minHeight = "auto";
    if (this.loadButton) {
      this.loadButton.remove();
      this.loadButton = null;
    }
    container.classList.remove("podlove-player-click-to-load");
    this.clearError();
  }

  clearError() {
    if (this.errorMessage) {
      this.errorMessage.hidden = true;
    }
  }

  handleLoadError(message: string = this.texts.loadError) {
    this.isInitialized = false;
    if (this.errorMessage) {
      this.errorMessage.textContent = message;
      this.errorMessage.hidden = false;
    }
    if (this.loadButton) {
      this.loadButton.disabled = false;
      this.loadButton.textContent = this.texts.retry;
    }
  }
}

customElements.define('podlove-player', PodlovePlayerElement);
