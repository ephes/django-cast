(function () {
  // Added to a preview while a worker still creates renditions of its images, or
  // when it could not. Placeholders end in a marker. Fetch the same preview again
  // and take over the pictures that are ready, so that the editor keeps the scroll
  // position. Originals that could not be scaled end in another marker.
  var script = document.currentScript || document.querySelector("script[data-cast-pending]");
  var marker = script.dataset.castPending;
  var failedMarker = script.dataset.castFailed;
  var MIN_DELAY_MS = 1000;
  var MAX_DELAY_MS = 15000;
  var GIVE_UP_AFTER_MS = 10 * 60 * 1000;

  function findPictures(root) {
    return Array.from(root.querySelectorAll("picture"));
  }

  function waits(description) {
    return description.waits;
  }

  // The script tag itself names both markers.
  function includes(page, text) {
    var tag = page.querySelector("script[data-cast-pending]");
    return page.documentElement.outerHTML.replace(tag ? tag.outerHTML : "", "").includes(text);
  }

  function removeMarked(link) {
    Array.from(link.attributes).forEach(function (attribute) {
      if (attribute.value.includes(marker)) {
        link.removeAttribute(attribute.name);
      }
    });
  }

  // A theme may show some images without <picture>, which only a reload replaces.
  function waitsOutsidePictures() {
    var rest = document.cloneNode(true);
    findPictures(rest).forEach(function (picture) {
      var link = picture.closest("a");
      if (link) {
        removeMarked(link);
      }
      picture.remove();
    });
    return includes(rest, marker);
  }

  // Only what the server sent counts from here on: scripts of the page may add
  // pictures and copy placeholders, for example into the modal of a gallery.
  var pictures = findPictures(document);
  var shown = pictures.map(describe);
  var waiting = shown.filter(waits).length;
  var reloadsWhenReady = waitsOutsidePictures();
  var lastProgress = Date.now();

  var notice = document.createElement("p");
  notice.setAttribute("role", "status");
  Object.assign(notice.style, {
    position: "fixed",
    insetInlineStart: "1rem",
    bottom: "1rem",
    zIndex: "2000",
    margin: "0",
    padding: "0.5rem 0.75rem",
    borderRadius: "0.25rem",
    background: "#222",
    color: "#fff",
    font: "0.875rem/1.4 system-ui, sans-serif",
  });
  document.body.append(notice);

  function takeOver(picture, fresh) {
    var link = picture.closest("a");
    var freshLink = fresh.closest("a");
    if (link && freshLink) {
      Array.from(link.attributes).forEach(function (attribute) {
        if (attribute.value.includes(marker) && freshLink.hasAttribute(attribute.name)) {
          link.setAttribute(attribute.name, freshLink.getAttribute(attribute.name));
        }
      });
    }
    picture.replaceChildren.apply(picture, Array.from(fresh.childNodes));
  }

  // A storage may sign the same address anew for every response.
  function describe(picture) {
    var image = picture.querySelector("img");
    return {
      alt: image?.getAttribute("alt"),
      address: image?.getAttribute("src")?.split(/[?#]/)[0],
      waits: picture.innerHTML.includes(marker),
    };
  }

  // Another tab may have added, removed or moved images since this page was loaded.
  function isSameDraft(fresh) {
    return (
      fresh.length === shown.length &&
      fresh.every(function (picture, index) {
        var old = shown[index];
        return old.alt === picture.alt && (old.waits || old.address === picture.address);
      })
    );
  }

  function update(html) {
    var page = new DOMParser().parseFromString(html, "text/html");
    var freshPictures = findPictures(page);
    var fresh = freshPictures.map(describe);
    var freshWaiting = fresh.filter(waits).length;
    if (freshWaiting < waiting) {
      lastProgress = Date.now();
    }
    waiting = freshWaiting;
    if (isSameDraft(fresh)) {
      fresh.forEach(function (picture, index) {
        if (shown[index].waits && !picture.waits) {
          takeOver(pictures[index], freshPictures[index]);
          shown[index] = picture;
        }
      });
    } else {
      reloadsWhenReady = true;
    }
    if (includes(page, marker)) {
      return false;
    }
    if (reloadsWhenReady) {
      window.location.reload();
    }
    return true;
  }

  function finish() {
    if (!includes(document, failedMarker)) {
      notice.remove();
      return;
    }
    notice.textContent = script.dataset.broken;
    Array.from(document.images).forEach(function (image) {
      if ((image.closest("picture") || image).outerHTML.includes(failedMarker)) {
        image.style.outline = "3px solid #c00";
      }
    });
  }

  function schedule(delay) {
    window.setTimeout(check, Math.min(Math.max(delay, MIN_DELAY_MS), MAX_DELAY_MS));
  }

  async function check() {
    if (Date.now() - lastProgress > GIVE_UP_AFTER_MS) {
      notice.textContent = script.dataset.gaveUp;
      return;
    }
    var started = Date.now();
    try {
      var response = await fetch(window.location.href, { credentials: "same-origin" });
      if (response.ok && update(await response.text())) {
        finish();
        return;
      }
    } catch (error) {
      // Offline or a restarting server: try again.
    }
    // Rendering a long preview takes a while, so leave the server mostly idle.
    schedule(4 * (Date.now() - started));
  }

  if (includes(document, marker)) {
    notice.textContent = script.dataset.waiting;
    schedule(MIN_DELAY_MS);
  } else {
    finish();
  }
})();
