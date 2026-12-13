interface BsModalInstance {
    show(): void;
    hide(): void;
    dispose(): void;
}

interface BsModalConstructor {
    new (element: HTMLElement): BsModalInstance;
}

// The gallery whose handlers listen on a modal: a modal shown by several galleries follows the last one.
const modalListeners = new WeakMap<HTMLElement, ImageGalleryBs4>();

export default class ImageGalleryBs4 extends HTMLElement {
    currentImage: HTMLElement | null;
    currentModal: HTMLElement | null;
    private boundThumbnailClick: (event: Event) => void;
    private boundFooterClick: (event: Event) => void;
    private boundKeydown: (event: KeyboardEvent) => void;
    private boundDismissClick: (event: Event) => void;
    private pendingModalImage: HTMLImageElement | null;
    private pendingFinalize: (() => void) | null;
    private loadingSequence: number;
    private bsModalInstance: BsModalInstance | null;
    private bsModalElement: HTMLElement | null;
    private ownedModals: Set<HTMLElement>;
	constructor () {
		super();
        this.currentImage = null;
        this.currentModal = null;
        this.boundThumbnailClick = this.handleThumbnailClick.bind(this);
        this.boundFooterClick = this.handleFooterClick.bind(this);
        this.boundKeydown = this.handleKeydown.bind(this);
        this.boundDismissClick = this.handleDismissClick.bind(this);
        this.pendingModalImage = null;
        this.pendingFinalize = null;
        this.loadingSequence = 0;
        this.bsModalInstance = null;
        this.bsModalElement = null;
        this.ownedModals = new Set();
    }
    static register(tagName: string):void {
        if ("customElements" in window) {
            customElements.define(tagName || "image-gallery-bs4", ImageGalleryBs4);
        }
    }
    replaceImage (direction: string):void {
        if (this.currentImage) {
            const which = this.currentImage.getAttribute(direction);
            if (which === "false") {
                return;
            }
            const targetElement:HTMLElement|null = this.querySelector("#" + which)
            if (targetElement) {
                this.setModalImage(targetElement);
            }
        }
    }
    private resolveModal(link?: HTMLElement): HTMLElement | null {
        if (link) {
            const target = link.getAttribute("data-target");
            if (target) {
                // Blocks saved without an id rendered the same target in every gallery,
                // so prefer this gallery's match over the first one in the page.
                const modals = Array.from(document.querySelectorAll<HTMLElement>(target));
                const modal = modals.find(candidate => this.ownsModal(candidate)) ?? modals[0];
                if (modal) {
                    return modal;
                }
            }
        }

        return this.querySelector<HTMLElement>(".modal");
    }

    private disposeBsModal(): void {
        if (this.bsModalInstance) {
            try { this.bsModalInstance.dispose(); } catch { /* already gone */ }
            this.bsModalInstance = null;
            this.bsModalElement = null;
        }
    }

    private focusModalAfterTransition(modal: HTMLElement): void {
        const focusIfShown = () => {
            if (modal.classList.contains("show")) {
                modal.focus();
            }
        };
        const dialog = modal.querySelector<HTMLElement>(".modal-dialog");
        if (dialog) {
            dialog.addEventListener("transitionend", focusIfShown, { once: true });
        }
        // Safety fallback in case CSS transition doesn't fire
        setTimeout(focusIfShown, 350);
    }

    private showModal(modal: HTMLElement | null): void {
        if (!modal) {
            return;
        }
        // Try jQuery plugin (legacy BS4 jQuery-plugin build)
        const jQuery = (window as unknown as { jQuery?: unknown }).jQuery;
        if (jQuery && typeof (jQuery as (el: HTMLElement) => { modal?: unknown })(modal).modal === "function") {
            (jQuery as (el: HTMLElement) => { modal: (cmd: string) => void })(modal).modal("show");
            return;
        }
        // Try bootstrap global (BS4.6.2 UMD exports build)
        const bootstrap = (window as unknown as { bootstrap?: { Modal?: BsModalConstructor } }).bootstrap;
        const ModalApi = bootstrap?.Modal;
        if (ModalApi) {
            if (this.bsModalElement !== modal) {
                this.disposeBsModal();
            }
            if (!this.bsModalInstance) {
                this.bsModalInstance = new ModalApi(modal);
                this.bsModalElement = modal;
            }
            this.bsModalInstance.show();
            this.focusModalAfterTransition(modal);
            return;
        }
        // Manual fallback (no Bootstrap JS at all)
        modal.classList.add("show");
        modal.style.display = "block";
        modal.removeAttribute("aria-hidden");
        modal.setAttribute("aria-modal", "true");
        document.body.classList.add("modal-open");
    }

    private hideModal(modal: HTMLElement): void {
        // Try jQuery plugin
        const jQuery = (window as unknown as { jQuery?: unknown }).jQuery;
        if (jQuery && typeof (jQuery as (el: HTMLElement) => { modal?: unknown })(modal).modal === "function") {
            (jQuery as (el: HTMLElement) => { modal: (cmd: string) => void })(modal).modal("hide");
            return;
        }
        // Try bootstrap.Modal instance
        if (this.bsModalInstance) {
            // BS4's hide() is blocked when _isTransitioning is stuck true.
            // Only force-clear when the modal is fully shown (stuck state),
            // not during a genuine in-progress transition.
            const inst = this.bsModalInstance as BsModalInstance & { _isTransitioning?: boolean };
            if (inst._isTransitioning && modal.classList.contains("show")) {
                inst._isTransitioning = false;
            }
            this.bsModalInstance.hide();
            return;
        }
        // Manual fallback
        this.closeModalNow(modal);
    }

    private closeModalNow(modal: HTMLElement): void {
        modal.classList.remove("show");
        modal.style.display = "none";
        modal.setAttribute("aria-hidden", "true");
        modal.removeAttribute("aria-modal");
        document.body.classList.remove("modal-open");
        modal.nextElementSibling?.classList.contains("modal-backdrop")
            ? modal.nextElementSibling.remove()
            : document.querySelector(".modal-backdrop")?.remove();
    }

    private getModalBody(modal: HTMLElement | null): HTMLElement | null {
        if (!modal) {
            return null;
        }
        return modal.querySelector<HTMLElement>(".modal-body");
    }

    private getModalImage(modal: HTMLElement | null): HTMLImageElement | null {
        if (!modal) {
            return null;
        }
        return modal.querySelector<HTMLImageElement>(".modal-body img");
    }

    private isModalImageReady(modalImage: HTMLImageElement): boolean {
        return modalImage.complete && modalImage.naturalWidth > 0;
    }

    private ensureLoadingIndicator(modalBody: HTMLElement): HTMLElement {
        let indicator = modalBody.querySelector<HTMLElement>(".cast-gallery-loading-indicator");
        if (!indicator) {
            indicator = document.createElement("div");
            indicator.className = "cast-gallery-loading-indicator";
            indicator.style.position = "absolute";
            indicator.style.inset = "0";
            indicator.style.display = "none";
            indicator.style.alignItems = "center";
            indicator.style.justifyContent = "center";
            indicator.style.zIndex = "1";
            indicator.style.pointerEvents = "none";

            const spinner = document.createElement("div");
            spinner.className = "spinner-border text-secondary";
            spinner.setAttribute("role", "status");
            spinner.setAttribute("aria-label", "Loading image");
            indicator.appendChild(spinner);

            modalBody.appendChild(indicator);
        }
        return indicator;
    }

    private setLoadingState(modal: HTMLElement, loading: boolean): void {
        const modalBody = this.getModalBody(modal);
        if (!modalBody) {
            return;
        }
        modalBody.style.position = "relative";
        const indicator = this.ensureLoadingIndicator(modalBody);
        indicator.style.display = loading ? "flex" : "none";
        modalBody.setAttribute("aria-busy", loading ? "true" : "false");

        const modalImage = this.getModalImage(modal);
        if (!modalImage) {
            return;
        }
        modalImage.style.transition = "opacity 120ms ease";
        modalImage.style.opacity = loading ? "0" : "1";
    }

    private applyAspectRatioFromThumbnail(img: HTMLElement, modalImage: HTMLImageElement): void {
        const width = Number(img.getAttribute("data-modal-width") ?? "");
        const height = Number(img.getAttribute("data-modal-height") ?? "");
        if (width > 0 && height > 0) {
            modalImage.style.aspectRatio = `${width} / ${height}`;
            return;
        }
        modalImage.style.removeProperty("aspect-ratio");
    }

    private ensureModalMediaSizing(modalImage: HTMLImageElement): void {
        const modalPicture = modalImage.parentElement as HTMLElement | null;
        if (modalPicture) {
            modalPicture.style.display = "block";
            modalPicture.style.width = "100%";
        }
        const modalLink = modalPicture?.parentElement as HTMLElement | null;
        if (modalLink && modalLink.tagName.toLowerCase() === "a") {
            modalLink.style.display = "block";
            modalLink.style.width = "100%";
        }
    }

    private syncImageLoadingState(modal: HTMLElement, modalImage: HTMLImageElement): void {
        this.clearPendingImageListeners();
        this.setLoadingState(modal, true);
        if (this.isModalImageReady(modalImage)) {
            this.setLoadingState(modal, false);
            return;
        }

        const sequence = ++this.loadingSequence;
        const finalize = () => {
            if (this.currentModal === modal && this.loadingSequence === sequence) {
                this.setLoadingState(modal, false);
            }
            if (this.pendingFinalize === finalize) {
                this.clearPendingImageListeners();
            }
        };
        this.pendingModalImage = modalImage;
        this.pendingFinalize = finalize;
        modalImage.addEventListener("load", finalize, { once: true });
        modalImage.addEventListener("error", finalize, { once: true });
    }

    private clearPendingImageListeners(): void {
        if (this.pendingModalImage && this.pendingFinalize) {
            this.pendingModalImage.removeEventListener("load", this.pendingFinalize);
            this.pendingModalImage.removeEventListener("error", this.pendingFinalize);
        }
        this.pendingModalImage = null;
        this.pendingFinalize = null;
    }

    private showModalImmediately(modal: HTMLElement | null): void {
        if (!modal) {
            return;
        }
        this.showModal(modal);
    }

    private bindModalEvents(modal: HTMLElement): void {
        const listener = modalListeners.get(modal);
        if (listener && listener !== this) {
            listener.unbindModalEvents(modal);
        }
        modalListeners.set(modal, this);
        const modalFooter = modal.querySelector(".modal-footer");
        if (modalFooter && !modalFooter.hasAttribute("data-gallery-footer-bound")) {
            modalFooter.addEventListener("click", this.boundFooterClick);
            modalFooter.setAttribute("data-gallery-footer-bound", "true");
        }

        if (!modal.hasAttribute("data-gallery-keydown-bound")) {
            modal.addEventListener("keydown", this.boundKeydown);
            modal.setAttribute("data-gallery-keydown-bound", "true");
        }

        if (!modal.hasAttribute("data-gallery-dismiss-bound")) {
            modal.addEventListener("click", this.boundDismissClick);
            modal.setAttribute("data-gallery-dismiss-bound", "true");
        }
    }

    private unbindModalEvents(modal: HTMLElement): void {
        if (modalListeners.get(modal) !== this) {
            return;
        }
        modalListeners.delete(modal);
        const modalFooter = modal.querySelector(".modal-footer");
        if (modalFooter && modalFooter.hasAttribute("data-gallery-footer-bound")) {
            modalFooter.removeEventListener("click", this.boundFooterClick);
            modalFooter.removeAttribute("data-gallery-footer-bound");
        }

        if (modal.hasAttribute("data-gallery-keydown-bound")) {
            modal.removeEventListener("keydown", this.boundKeydown);
            modal.removeAttribute("data-gallery-keydown-bound");
        }

        if (modal.hasAttribute("data-gallery-dismiss-bound")) {
            modal.removeEventListener("click", this.boundDismissClick);
            modal.removeAttribute("data-gallery-dismiss-bound");
        }
    }

    private ownsModal(modal: HTMLElement): boolean {
        // A modal rendered inside this gallery is its own, also after it moved to the body.
        return this.ownedModals.has(modal) || this.contains(modal);
    }

    private ensureModalInBody(modal: HTMLElement): void {
        // Before the move, record the gallery the modal was rendered in as its owner, or this one
        // for a modal outside any gallery that no gallery owns yet. Galleries rendered with the
        // same id share a data-gallery-owner value, so that value cannot tell them apart.
        const renderer = modal.closest("image-gallery-bs4");
        const unclaimed = !renderer && !modal.hasAttribute("data-gallery-owner");
        const owner = renderer instanceof ImageGalleryBs4 ? renderer : unclaimed ? this : null;
        if (owner) {
            owner.ownedModals.add(modal);
            if (owner.id && !modal.hasAttribute("data-gallery-owner")) {
                modal.setAttribute("data-gallery-owner", owner.id);
            }
        }
        // Bootstrap modals need to live at the document body to avoid scroll/clip issues.
        if (modal.parentElement !== document.body) {
            document.body.appendChild(modal);
        }
        this.bindModalEvents(modal);
    }

    private cleanupModal(): void {
        this.clearPendingImageListeners();
        this.disposeBsModal();
        // Remove only modals this gallery owns; another gallery may still use the one it showed last.
        // A modal that is open loses its handlers or its node here, so close it first.
        for (const modal of this.ownedModals) {
            if (modal.parentElement === document.body) {
                if (modal.classList.contains("show")) {
                    this.closeModalNow(modal);
                }
                modalListeners.get(modal)?.unbindModalEvents(modal);
                modal.remove();
            }
        }
        this.ownedModals.clear();
        if (this.currentModal && modalListeners.get(this.currentModal) === this) {
            if (this.currentModal.classList.contains("show")) {
                this.closeModalNow(this.currentModal);
            }
            this.unbindModalEvents(this.currentModal);
        }
        this.currentModal = null;
    }

    setModalImage(img: HTMLElement, modal?: HTMLElement | null):void {
        this.currentImage = img;
        if (!img.parentNode) {
            console.error("No parent node for image: ", img);
            return;
        }
        const thumbnailPicture = img.parentNode;
        if (!thumbnailPicture.parentNode) {
            console.error("No parent node for thumbnail picture: ", thumbnailPicture);
            return;
        }
        const fullUrl = (thumbnailPicture.parentNode as Element).getAttribute("data-full") ?? "";
        const thumbnailSource = thumbnailPicture.querySelector("source");
        if (!thumbnailSource) {
            console.error("No thumbnail source for picture: ", thumbnailPicture);
            return;
        }
        const resolvedModal = modal ?? this.currentModal ?? this.resolveModal();
        if (!resolvedModal) {
            console.error("No modal for image gallery: ", this);
            return;
        }
        this.ensureModalInBody(resolvedModal);
        this.currentModal = resolvedModal;
        const modalBody = resolvedModal.querySelector(".modal-body");
        if (!modalBody) {
            console.error("No modal body for modal: ", this);
            return;
        }
        const modalFooter = resolvedModal.querySelector(".modal-footer");
        if (!modalFooter) {
            console.error("No modal footer for modal: ", this);
            return;
        }

        const sourceAttributes = [
            { attr: "data-modal-srcset", prop: "srcset" },
            { attr: "data-modal-src", prop: "src" },
            { attr: "type", prop: "type" },
            { attr: "data-modal-sizes", prop: "sizes" },
        ];

        const modalSource = modalBody.querySelector("source");
        if (!modalSource) {
            console.error("No modal source for modal body: ", modalBody);
            return;
        }
        for (const { attr, prop } of sourceAttributes) {
            const value = thumbnailSource.getAttribute(attr);
            if (value) {
                modalSource.setAttribute(prop, value);
            }
        }

        const imgAttributes = [
            { attr: "alt", prop: "alt" },
            { attr: "data-prev", prop: "data-prev" },
            { attr: "data-next", prop: "data-next" },
            { attr: "data-fullsrc", prop: "src" },
            { attr: "data-modal-srcset", prop: "srcset" },
            { attr: "data-modal-sizes", prop: "sizes" },
            { attr: "data-modal-height", prop: "height"},
            { attr: "data-modal-width", prop: "width"},
        ];

        const modalImage = modalBody.querySelector("img");
        if (!modalImage) {
            console.error("No modal image for modal body: ", modalBody);
            return;
        }
        (modalImage.parentNode?.parentNode as Element).setAttribute("href", fullUrl);
        for (const { attr, prop } of imgAttributes) {
            const value = img.getAttribute(attr);
            if (value) {
                modalImage.setAttribute(prop, value);
            }
        }
        if (!img.hasAttribute("data-modal-width")) {
            modalImage.removeAttribute("width");
        }
        if (!img.hasAttribute("data-modal-height")) {
            modalImage.removeAttribute("height");
        }
        this.ensureModalMediaSizing(modalImage);
        this.applyAspectRatioFromThumbnail(img, modalImage);
        this.syncImageLoadingState(resolvedModal, modalImage);

        let buttons = "";
        // prev button
        const prev = modalImage.getAttribute("data-prev");
        if (prev !== "false") {
            buttons = buttons + '<button id="data-prev" type="button" class="btn btn-primary">Prev</button>'
        } else {
            buttons = buttons + '<button id="data-prev" type="button" class="btn btn-primary disabled">Prev</button>'
        }

        // next button
        const next = modalImage.getAttribute("data-next");
        if (next !== "false") {
            buttons = buttons + '<button id="data-next" type="button" class="btn btn-primary">Next</button>'
        } else {
            buttons = buttons + '<button id="data-next" type="button" class="btn btn-primary disabled">Next</button>'
        }
        modalFooter.innerHTML = buttons;
    }

    private handleThumbnailClick(event: Event) {
        const target = event.target as HTMLElement | null;
        if (!target) {
            return;
        }
        const link = target.closest("a.cast-gallery-modal") as HTMLElement | null;
        if (!link || !this.contains(link)) {
            return;
        }
        event.preventDefault();
        event.stopPropagation();
        const img = link.querySelector('img');
        if (img) {
            const modal = this.resolveModal(link);
            this.setModalImage(img, modal);
            this.showModalImmediately(modal);
        } else {
            console.error("No img element found in clicked thumbnail");
        }
    }

    private handleFooterClick(event: Event) {
        const target = event.target as Element;
        if (target.matches("#data-prev, #data-next")) {
            this.replaceImage(target.id);
        }
    }

    private handleDismissClick(event: Event) {
        const target = event.target as HTMLElement | null;
        if (!target?.closest('[data-dismiss="modal"]')) {
            return;
        }
        event.preventDefault();
        if (this.currentModal) {
            this.hideModal(this.currentModal);
        }
    }

    private handleKeydown(event: KeyboardEvent) {
        if (event.key === "ArrowLeft") {
            this.replaceImage("data-prev");
        }
        if (event.key === "ArrowRight") {
            this.replaceImage("data-next");
        }
        if (event.key === "Escape" && this.currentModal) {
            this.hideModal(this.currentModal);
        }
    }

    connectedCallback() {
        if (!this.hasAttribute("data-gallery-click-bound")) {
            this.addEventListener("click", this.boundThumbnailClick);
            this.setAttribute("data-gallery-click-bound", "true");
        }
    }

    disconnectedCallback() {
        if (this.hasAttribute("data-gallery-click-bound")) {
            this.removeEventListener("click", this.boundThumbnailClick);
            this.removeAttribute("data-gallery-click-bound");
        }
        this.cleanupModal();
    }
}

// Define the new web component
ImageGalleryBs4.register("image-gallery-bs4");
