/* The page "Post photos". The photos are uploaded while the person is still writing.

   A tap on "Publish" or "Save as draft" makes an order: exactly what the page shows at that moment, under a
   key of its own. While the order is on its way the page is locked, so nothing else can be published than
   what was confirmed. Its state is
     waiting   the last photos are still uploading
     stopped   photos are missing; the page is open again, and any change drops the order
     sending   the server has been asked
     unclear   it did not answer, so the post may exist; only the same order may be sent again */
(function() {
    'use strict';

    var form = document.getElementById('cast-photos');
    if (!form) return;
    var options = JSON.parse(document.getElementById('cast-photos-options').textContent);
    var texts = options.texts;
    var counted = window.castPhotos.counted.bind(null, texts);
    function part(name) { return form.querySelector('[data-photos-' + name + ']'); }

    var picker = part('input');
    var fields = {title: part('title'), text: part('text'), blog: part('blog'), collection: part('collection')};
    var buttons = {publish: part('publish'), draft: part('draft')};
    var tiles = new Map();
    var order = null;  // {state, publish, written, body}; body is what was sent, with the key
    var restored = false;
    var leaving = false;
    var storageKey = 'cast-photos:' + options.account;
    var wakeLock = null;

    var uploader = new window.castPhotos.Uploader(Object.assign({}, options, {
        token: document.querySelector('[data-photos-token] [name=csrfmiddlewaretoken]').value,
        data: () => ({collection: fields.collection.value}),
        onChange: changed,
        reconnected: resume,
    }));

    function isLocked() { return Boolean(order) && order.state !== 'stopped'; }

    /* Safari drops a click if the text of the button is replaced between pressing and releasing the mouse, and
       this happens with every bit of progress. So leave a text alone that is right already. */
    function label(element, text) {
        if (element.textContent !== text) element.textContent = text;
    }

    /* What the person has written, and where it goes. */
    function written() {
        return {parent: Number(fields.blog.value), title: fields.title.value, text: fields.text.value};
    }

    /* Photos */

    async function choose(files) {
        if (!files.length || isLocked()) return;
        order = null;
        notice('');
        var items = await uploader.add(files);
        items.forEach(item => tiles.set(item, createTile(item)));
        part('list').replaceChildren(...uploader.items.map(item => tiles.get(item)));
        var message = counted('chosen', uploader.items.length);
        if (items.length < files.length) message += '. ' + counted('known', files.length - items.length);
        announce(message);
        changed();
        for (var item of items) {
            var canvas = tiles.get(item).querySelector('canvas');
            try {
                await window.castPhotos.drawThumbnail(item.file, canvas);
                canvas.hidden = false;
                item.preview = window.castPhotos.preview(canvas);
            } catch (error) { /* the browser does not know the format, so the name has to do */ }
        }
    }

    function createTile(item) {
        var tile = part('tile').content.firstElementChild.cloneNode(true);
        tile.querySelector('canvas').setAttribute('aria-label', item.file.name);
        tile.querySelector('.cast-photos__name').textContent = item.file.name;
        var remove = tile.querySelector('button');
        remove.setAttribute('aria-label', texts.remove.replace('%s', item.file.name));
        remove.addEventListener('click', () => removePhoto(item));
        return tile;
    }

    function removePhoto(item) {
        if (isLocked()) return;
        order = null;
        notice('');
        var tile = tiles.get(item);
        var next = tile.nextElementSibling || tile.previousElementSibling;
        (next ? next.querySelector('button') : picker).focus();
        tile.remove();
        tiles.delete(item);
        if (item.state !== 'refused' || item.lost) {
            uploader.post(options.remove_url, {key: item.key}).then(result => {
                if (window.castPhotos.isOtherAccount(result.answer)) notice(texts.other_account);
            });
        }
        uploader.remove(item);
        announce(texts.removed.replace('%s', item.file.name));
    }

    /* What the page shows */

    function changed() {
        var pending = uploader.pending.length;
        var failed = uploader.having('failed', 'refused');
        if (order && order.state === 'waiting' && !uploader.busy) {
            if (!failed.length) {
                send();  // and show it
                return;
            }
            order.state = 'stopped';
            notice(texts.interrupted);
        }
        uploader.items.forEach(item => {
            var tile = tiles.get(item);
            if (!tile) return;  // still being added
            var state = item.state === 'pausing' ? 'waiting' : item.state === 'refused' ? 'failed' : item.state;
            tile.dataset.state = state;
            tile.querySelector('.cast-photos__state').textContent = texts['is_' + state];
            tile.querySelector('progress').value = item.progress;
        });
        showProgress(pending);
        showProblems(failed);
        showButtons(pending, failed.length);
        keepAwake(pending > 0);
        saveSoon();
    }

    var wasPending = false;
    function showProgress(pending) {
        var count = uploader.items.length;
        var done = uploader.having('done').length;
        label(part('picker'), count ? texts.add : part('picker').dataset.first);
        part('summary').hidden = !count;
        part('count').textContent = pending ? counted('uploading', pending)
            : done === count ? counted('uploaded', count) : counted('missing', count - done);
        part('total').value = count ? uploader.items.reduce((sum, item) => sum + item.progress, 0) / count : 0;
        part('total').hidden = !pending;
        if (wasPending && !pending && count) announce(part('count').textContent);
        wasPending = pending > 0;
    }

    function showProblems(failed) {
        var names = failed.map(item => item.file.name + item.error).join();
        var box = part('problems');
        if (box.dataset.names === names) return;  // do not read the same again
        box.dataset.names = names;
        box.hidden = !failed.length;
        // The same reason for many photos is one sentence.
        var reasons = new Map();
        failed.forEach(item => reasons.set(item.error, (reasons.get(item.error) || []).concat(item.file.name)));
        part('reasons').replaceChildren(...Array.from(reasons, ([reason, files]) => {
            var line = document.createElement('li');
            var name = document.createElement('strong');
            name.textContent = files.length > 3 ? files.slice(0, 3).join(', ') + ' …' : files.join(', ');
            line.append(name, ' ', reason);
            return line;
        }));
        part('login').hidden = !failed.some(item => item.state === 'failed' && item.loggedOut);
    }

    function canPublish() {
        var choice = fields.blog.selectedOptions ? fields.blog.selectedOptions[0] : fields.blog;
        return choice.dataset.canPublish === 'true';
    }

    function showButtons(pending, missing) {
        var without = missing && !pending && uploader.having('done').length;
        var allowed = canPublish();
        var state = order ? order.state : '';
        var underway = state === 'waiting' || state === 'sending';
        Object.keys(buttons).forEach(kind => {
            label(buttons[kind], without ? counted(kind + '_without', missing) : texts[kind]);
            buttons[kind].hidden = underway;
        });
        buttons.publish.hidden = buttons.publish.hidden || !allowed;
        buttons.draft.classList.toggle('button-secondary', allowed);
        part('draft-only').hidden = allowed;
        part('wait').hidden = !underway;
        part('wait-text').textContent = !underway ? '' : state === 'sending' ? texts.sending
            : order.publish ? texts.publish_later : texts.draft_later;
        part('cancel').hidden = state === 'sending';
        // The way out if the same order fails again and again
        part('restart').hidden = state === 'sending' || !(restored || state === 'unclear');
        part('restored').hidden = !restored;
        // The photos of an order that was sent are settled.
        part('retry').hidden = Boolean(order && order.body) || !uploader.having('failed').length;
        var locked = isLocked();
        fields.title.readOnly = fields.text.readOnly = locked;
        picker.disabled = locked;
        fields.collection.disabled = uploader.items.length > 0;
        fields.blog.disabled = locked;
        form.classList.toggle('cast-photos--locked', locked);
    }

    function notice(text) {
        var box = part('notice');
        box.textContent = text;
        box.hidden = !text;
        if (text) box.scrollIntoView({block: 'nearest'});
    }

    function announce(text) {
        part('live').textContent = text;
    }

    /* A phone that goes to sleep stops the upload. */
    async function keepAwake(wanted) {
        if (!navigator.wakeLock) return;
        if (!wanted && wakeLock) {
            wakeLock.release().catch(() => {});
            wakeLock = null;
        } else if (wanted && (!wakeLock || wakeLock.released) && document.visibilityState === 'visible') {
            wakeLock = {released: false, release: async () => {}};
            try {
                wakeLock = await navigator.wakeLock.request('screen');
                if (!uploader.pending.length) keepAwake(false);
            } catch (error) { /* a low battery, for example */ }
        }
    }

    /* The post */

    /* The network is back, or the person wants to try the missing photos again. Then the order goes on, too. */
    function resume() {
        if (order && order.body) {
            if (order.state === 'unclear') send();
            return;
        }
        if (order) {
            order.state = 'waiting';
            notice('');
        }
        uploader.retry();
    }

    function submit(publish) {
        notice('');
        if (order && order.body) {
            order.body.publish = publish;
            send();
        } else if (!uploader.busy && !uploader.having('done').length) {
            order = null;
            notice(texts.choose_first);
            picker.focus();
        } else {
            order = {state: 'waiting', publish: publish, written: written()};
            if (uploader.busy) {
                changed();
                part('cancel').focus();
            } else {
                send();  // without the missing photos, as the button says
            }
        }
    }

    async function send() {
        var wasUnclear = Boolean(order.body);
        order.body = order.body || Object.assign({
            key: window.castPhotos.uuid(),
            photos: uploader.having('done').map(item => item.id),
            publish: order.publish,
        }, order.written);
        order.state = 'sending';
        notice('');
        changed();
        save();
        var result = await uploader.post(options.post_url, order.body);
        var answer = result.answer;
        if (answer && answer.url) {
            leave(answer.url);
            return;
        }
        var isOther = window.castPhotos.isOtherAccount(answer);
        if (result.status === 403 || isOther) {
            // This says nothing about an earlier attempt without an answer.
            if (wasUnclear) order.state = 'unclear';
            else order = null;
            notice(isOther ? texts.other_account : answer ? texts.forbidden_post : texts.logged_out);
        } else if (result.status >= 400 && result.status < 500 && answer) {
            // There is no post with this key.
            forget(order.body.photos, answer);
            order = null;
            notice(window.castPhotos.messages(answer));
        } else {
            order.state = 'unclear';
            notice(texts.unclear);
        }
        changed();
        save();
    }

    /* Somebody deleted these photos from the library in the meantime. Upload them again. */
    function forget(ids, answer) {
        ids.forEach((id, index) => {
            var errors = (answer.errors || {})['photos.' + index];
            var item = uploader.items.find(other => other.id === id);
            if (!errors || !item) return;
            Object.assign(item, {
                // After the page was loaded again there is no file to upload.
                state: item.file instanceof File ? 'failed' : 'refused',
                error: errors[0].message, key: window.castPhotos.uuid(), progress: 0, loggedOut: false,
            });
        });
    }

    /* A phone likes to load a page again that was in the background, so this tab remembers what is there. */

    var saving = null;
    function saveSoon() {
        saving = saving || setTimeout(save, 300);
    }

    function save() {
        clearTimeout(saving);
        saving = null;
        var state = Object.assign(written(), {
            collection: fields.collection.value,
            body: order && order.body,
            photos: uploader.items.map(item => ({
                file: {name: item.file.name, size: item.file.size, lastModified: item.file.lastModified},
                key: item.key, recorded: item.recorded, preview: item.preview,
                id: item.state === 'done' ? item.id : null,
            })),
        });
        try {
            if (leaving || !(state.photos.length || state.title || state.text)) {
                sessionStorage.removeItem(storageKey);
                return;
            }
            try {
                sessionStorage.setItem(storageKey, JSON.stringify(state));
            } catch (error) {  // too much for the browser, so without the pictures
                state.photos.forEach(photo => delete photo.preview);
                sessionStorage.setItem(storageKey, JSON.stringify(state));
            }
        } catch (error) { /* the browser stores nothing */ }
    }

    function restore() {
        var state = null;
        try {
            state = JSON.parse(sessionStorage.getItem(storageKey));
        } catch (error) { /* the browser stores nothing */ }
        if (!state) return;
        fields.title.value = state.title;
        fields.text.value = state.text;
        select(fields.blog, state.parent);
        select(fields.collection, state.collection);
        // What was missing in an order that was sent is not wanted any more.
        uploader.items = state.photos.filter(photo => photo.id || !state.body).map(photo => Object.assign(photo, {tries: 0}, photo.id ? {
            state: 'done', progress: 1,
        } : {
            state: 'refused', progress: 0, lost: true, error: texts.lost,
        }));
        uploader.items.forEach(item => {
            var tile = createTile(item);
            tiles.set(item, tile);
            part('list').append(tile);
            if (item.preview) showPreview(item.preview, tile.querySelector('canvas'));
        });
        if (state.body) {
            order = {state: 'unclear', publish: state.body.publish, body: state.body};
            notice(texts.unclear);
        }
        restored = true;
    }

    function select(field, value) {
        if (Array.from(field.options || []).some(option => option.value === String(value))) field.value = value;
    }

    function showPreview(address, canvas) {
        var picture = new Image();
        picture.addEventListener('load', () => {
            canvas.width = picture.width;
            canvas.height = picture.height;
            canvas.getContext('2d').drawImage(picture, 0, 0);
            canvas.hidden = false;
        });
        picture.src = address;
    }

    /* Go to another page and leave nothing here. */
    function leave(address) {
        leaving = true;
        save();
        window.location.assign(address);
    }

    picker.addEventListener('change', () => {
        var files = Array.from(picker.files);
        picker.value = '';
        choose(files);
    });
    buttons.publish.addEventListener('click', () => submit(true));
    buttons.draft.addEventListener('click', () => submit(false));
    part('retry').addEventListener('click', () => {
        notice('');
        picker.focus();  // the button goes away
        resume();
    });
    form.addEventListener('input', () => {
        if (order && !order.body && JSON.stringify(order.written) !== JSON.stringify(written())) {
            order = null;
            notice('');
        }
        changed();
    });
    part('cancel').addEventListener('click', () => {
        order = null;
        changed();
        buttons[canPublish() ? 'publish' : 'draft'].focus();
    });
    part('discard').addEventListener('click', () => {
        if (window.confirm(order && order.body ? texts.discard_unclear : texts.discard)) leave(options.page_url);
    });
    form.addEventListener('submit', event => event.preventDefault());
    form.addEventListener('dragover', event => event.preventDefault());
    form.addEventListener('drop', event => {
        event.preventDefault();
        choose(Array.from(event.dataTransfer.files));
    });
    document.addEventListener('visibilitychange', () => {
        keepAwake(uploader.pending.length > 0);
        if (document.visibilityState === 'hidden') save();
    });
    window.addEventListener('pagehide', save);
    window.addEventListener('beforeunload', event => {
        if (leaving || !(uploader.items.length || fields.title.value || fields.text.value)) return;
        event.preventDefault();
        event.returnValue = '';
    });
    // Back from the finished post: start with an empty page, not with the photos of that post.
    window.addEventListener('pageshow', event => {
        if (event.persisted && leaving) window.location.reload();
    });
    restore();
    changed();
})();
