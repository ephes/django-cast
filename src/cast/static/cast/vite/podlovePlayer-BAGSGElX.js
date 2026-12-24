import{t as e}from"./defineProperty-D36W847_.js";var t=null,n=null,r=null,i=0,a=200,o=`200px 0px`,s=`data-load-mode`,c=`click`,l={load:`Load player`,loadLabel:`Load audio player`,loading:`Loading player...`,retry:`Try again`,loadError:`Unable to load the audio player. Please try again.`,missingEmbed:`Unable to load the audio player because no Podlove embed script is configured.`},u=`data-podlove-embed`,d=`data-podlove-embed-loaded`,f=`data-podlove-embed-failed`,p=`podlove-player-styles`,m=`color_scheme`,h=`#1e293b`,g=`#ffffff`;function _(){return document.readyState===`complete`?Promise.resolve():(n||(n=new Promise(e=>{window.addEventListener(`load`,()=>e(),{once:!0})})),n)}function v(){return r||(r=new IntersectionObserver((e,t)=>{e.forEach(e=>{if(!e.isIntersecting)return;let n=e.target;n instanceof T&&n.isCurrentObservation(t)&&(t.unobserve(n),n.observer=null,n.scheduleInitialize())})},{rootMargin:o})),r}function y(e){return typeof podlovePlayer==`function`?Promise.resolve():t||(t=new Promise((t,n)=>{var r;let i=document.querySelector(`script[${u}]`);(i==null?void 0:i.getAttribute(f))===`true`&&(i.remove(),i=null);let a=(r=i)==null?document.createElement(`script`):r,o=e=>{a.setAttribute(f,`true`),a.remove(),n(Error(e))},s=()=>{a.removeEventListener(`error`,c),typeof podlovePlayer==`function`?(a.setAttribute(d,`true`),t()):o(`Podlove embed script did not install an initializer`)},c=()=>{a.removeEventListener(`load`,s),o(`Failed to load Podlove embed script`)};a.getAttribute(d)===`true`?s():(a.addEventListener(`load`,s,{once:!0}),a.addEventListener(`error`,c,{once:!0}),i||(a.src=e,a.async=!0,a.setAttribute(u,`true`),document.head.appendChild(a)))}).finally(()=>{t=null}),t)}function b(e){return typeof window.requestIdleCallback==`function`?window.requestIdleCallback(()=>e(),{timeout:a}):window.setTimeout(()=>e(),0)}function x(e){typeof window.cancelIdleCallback==`function`?window.cancelIdleCallback(e):window.clearTimeout(e)}function S(){var e,t;let n=document.documentElement.getAttribute(`data-bs-theme`)||document.documentElement.getAttribute(`data-theme`)||((e=document.body)==null?void 0:e.getAttribute(`data-bs-theme`))||((t=document.body)==null?void 0:t.getAttribute(`data-theme`));return n===`light`||n===`dark`?n:null}function C(){let e=S();return e?e===`dark`:typeof window.matchMedia==`function`&&window.matchMedia(`(prefers-color-scheme: dark)`).matches}function w(e){if(!C())return e;let t=e.indexOf(`#`),n=t===-1?e:e.slice(0,t),r=t===-1?``:e.slice(t),i=n.indexOf(`?`),a=i===-1?n:n.slice(0,i),o=i===-1?``:n.slice(i+1),s=new URLSearchParams(o);if(s.has(m))return e;s.set(m,`dark`);let c=s.toString();return c?`${a}?${c}${r}`:`${a}${r}`}var T=class extends HTMLElement{constructor(){super(),e(this,`observer`,void 0),e(this,`connectionGeneration`,0),e(this,`isInitialized`,void 0),e(this,`isScheduled`,void 0),e(this,`idleHandle`,void 0),e(this,`loadButton`,void 0),e(this,`clickHandler`,void 0),e(this,`errorMessage`,void 0),e(this,`playerDiv`,void 0),e(this,`texts`,l),this.observer=null,this.isInitialized=!1,this.isScheduled=!1,this.idleHandle=null,this.loadButton=null,this.clickHandler=null,this.errorMessage=null,this.playerDiv=null}connectedCallback(){let e=++this.connectionGeneration,t=this.shouldClickToLoad();try{this.texts=Object.assign({},l,JSON.parse(this.getAttribute(`data-texts`)||`{}`))}catch(e){}this.renderPlaceholder(t),t?this.setupClickToLoad():document.readyState===`complete`?this.observeElement():_().then(()=>{this.isConnected&&this.connectionGeneration===e&&this.observeElement()})}disconnectedCallback(){this.observer&&(this.observer.unobserve(this),this.observer===r&&(r=null),this.observer=null),this.loadButton&&this.clickHandler&&this.loadButton.removeEventListener(`click`,this.clickHandler),this.idleHandle!==null&&(x(this.idleHandle),this.idleHandle=null,this.isScheduled=!1,this.loadButton&&(this.loadButton.disabled=!1,this.loadButton.textContent=this.texts.load))}shouldClickToLoad(){return this.getAttribute(s)===c}renderPlaceholder(e){if(this.querySelector(`.podlove-player-container`))return;if(!document.getElementById(p)){let e=document.createElement(`style`);e.id=p,e.textContent=`
        podlove-player .podlove-player-container {
          width: 100%;
          max-width: 936px;
          min-height: 300px;
          margin: 0 auto;
          background-color: ${g};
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
          background-color: ${g};
        }
        @media (prefers-color-scheme: dark) {
          podlove-player .podlove-player-container {
            background-color: ${h};
          }
          podlove-player .podlove-player-container iframe {
            background-color: ${h};
            color-scheme: dark;
          }
        }
        html[data-bs-theme="dark"] podlove-player .podlove-player-container,
        html[data-theme="dark"] podlove-player .podlove-player-container,
        body[data-bs-theme="dark"] podlove-player .podlove-player-container,
        body[data-theme="dark"] podlove-player .podlove-player-container {
          background-color: ${h};
        }
        html[data-bs-theme="dark"] podlove-player .podlove-player-container iframe,
        html[data-theme="dark"] podlove-player .podlove-player-container iframe,
        body[data-bs-theme="dark"] podlove-player .podlove-player-container iframe,
        body[data-theme="dark"] podlove-player .podlove-player-container iframe {
          background-color: ${h};
          color-scheme: dark;
        }
        html[data-bs-theme="light"] podlove-player .podlove-player-container iframe,
        html[data-theme="light"] podlove-player .podlove-player-container iframe,
        body[data-bs-theme="light"] podlove-player .podlove-player-container iframe,
        body[data-theme="light"] podlove-player .podlove-player-container iframe {
          background-color: ${g};
          color-scheme: light;
        }
        html[data-bs-theme="light"] podlove-player .podlove-player-container,
        html[data-theme="light"] podlove-player .podlove-player-container,
        body[data-bs-theme="light"] podlove-player .podlove-player-container,
        body[data-theme="light"] podlove-player .podlove-player-container {
          background-color: ${g};
        }
      `,document.head.appendChild(e)}let t=document.createElement(`div`);t.classList.add(`podlove-player-container`),e&&t.classList.add(`podlove-player-click-to-load`),this.appendChild(t);let n=document.createElement(`p`);if(n.classList.add(`podlove-player-error`),n.hidden=!0,n.setAttribute(`role`,`alert`),n.textContent=this.texts.loadError,t.appendChild(n),this.errorMessage=n,e){let e=document.createElement(`button`);e.type=`button`,e.textContent=this.texts.load,e.classList.add(`podlove-player-button`),e.setAttribute(`aria-label`,this.texts.loadLabel),t.appendChild(e),this.loadButton=e}}observeElement(){this.observer=v(),this.observer.observe(this)}isCurrentObservation(e){return this.isConnected&&this.observer===e}setupClickToLoad(){this.loadButton&&(this.clickHandler=()=>{this.clearError(),this.loadButton&&(this.loadButton.disabled=!0,this.loadButton.textContent=this.texts.loading),this.scheduleInitialize()},this.loadButton.addEventListener(`click`,this.clickHandler))}scheduleInitialize(){this.isInitialized||this.isScheduled||(this.isScheduled=!0,this.idleHandle=b(()=>{this.idleHandle=null,this.isScheduled=!1,this.initializePlayer()}))}initializePlayer(){if(this.isInitialized)return;let e=this.querySelector(`.podlove-player-container`);if(!e)return;let t=this.getAttribute(`data-url`);if(!t)return;let n=this.getAttribute(`id`);n||(n=`podlove-player-${Date.now()}`,this.setAttribute(`id`,n)),this.dataset.playerInstanceId||(i+=1,this.dataset.playerInstanceId=String(i));let r=`${n}-player-${this.dataset.playerInstanceId}`;this.isInitialized=!0,this.clearError();let a=w(this.getAttribute(`data-config`)||`/api/audios/player_config/`),o=this.getAttribute(`data-template`),s=this.getAttribute(`data-embed`),{hostname:c,port:l}=window.location,u=()=>{if(typeof podlovePlayer!=`function`){this.handleLoadError();return}let n=new Set(e.childNodes),i=this.getOrCreatePlayerDiv(e,r,o);try{podlovePlayer(i,t,a)}catch(t){i.remove(),this.playerDiv=null;for(let t of Array.from(e.childNodes))n.has(t)||t.remove();this.handleLoadError();return}this.finalizeLoad(e)};typeof podlovePlayer==`function`?u():s?(c===`localhost`&&s.startsWith(`/`)&&(s=`http://localhost:${l}${s}`),y(s).then(u,()=>this.handleLoadError())):this.handleLoadError(this.texts.missingEmbed)}getOrCreatePlayerDiv(e,t,n){return this.playerDiv||(this.playerDiv=document.createElement(`div`),this.playerDiv.classList.add(`podlove-player-host`)),e.contains(this.playerDiv)||e.appendChild(this.playerDiv),this.playerDiv.id=t,n===null?this.playerDiv.removeAttribute(`data-template`):this.playerDiv.setAttribute(`data-template`,n),this.playerDiv}finalizeLoad(e){e instanceof HTMLElement&&(e.style.minHeight=`auto`),this.style.minHeight=`auto`,this.loadButton&&(this.loadButton.remove(),this.loadButton=null),e.classList.remove(`podlove-player-click-to-load`),this.clearError()}clearError(){this.errorMessage&&(this.errorMessage.hidden=!0)}handleLoadError(e=this.texts.loadError){this.isInitialized=!1,this.errorMessage&&(this.errorMessage.textContent=e,this.errorMessage.hidden=!1),this.loadButton&&(this.loadButton.disabled=!1,this.loadButton.textContent=this.texts.retry)}};customElements.define(`podlove-player`,T);