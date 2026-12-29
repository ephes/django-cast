/* The page "Post photos". The photos are uploaded while the person is still writing. */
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
    var key = window.castPhotos.uuid();  // of the post, the same for every attempt
    var intent = null;    // "publish" or "draft", chosen while photos are still on their way
    var interrupted = null;  // like intent, if photos failed and nobody has changed anything since
    var sending = false;
    var unclear = null;   // like intent, if the server did not answer whether the post exists
    var leaving = false;
    var wakeLock = null;

    var uploader = new window.castPhotos.Uploader(Object.assign({}, options, {
        token: document.querySelector('[data-photos-token] [name=csrfmiddlewaretoken]').value,
        data: () => ({collection: fields.collection.value}),
        onChange: changed,
    }));

    /* Photos */

    async function choose(files) {
        if (!files.length || sending || unclear) return;
        interrupted = null;
        notice('');
        var items = await uploader.add(files);
        items.forEach(item => tiles.set(item, createTile(item)));
        part('list').append(...uploader.items.map(item => tiles.get(item)));
        var message = counted('chosen', uploader.items.length);
        if (items.length < files.length) message += '. ' + counted('known', files.length - items.length);
        announce(message);
        changed();
        for (var item of items) {
            var canvas = tiles.get(item).querySelector('canvas');
            try {
                await window.castPhotos.drawThumbnail(item.file, canvas);
                canvas.hidden = false;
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
        if (sending || unclear) return;
        interrupted = null;
        var tile = tiles.get(item);
        var next = tile.nextElementSibling || tile.previousElementSibling;
        (next ? next.querySelector('button') : picker).focus();
        tile.remove();
        tiles.delete(item);
        if (item.state !== 'refused') uploader.post(options.remove_url, {key: item.key});
        uploader.remove(item);
        announce(texts.removed.replace('%s', item.file.name));
    }

    /* What the page shows */

    function changed() {
        var pending = uploader.pending.length;
        var failed = uploader.having('failed', 'refused');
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
        if (intent && !uploader.busy) {
            var chosen = intent;
            intent = null;
            showButtons(pending, failed.length);
            if (failed.length) {
                interrupted = chosen;
                notice(texts.interrupted);
            } else {
                finish(chosen);
            }
        } else if (!failed.length && part('notice').textContent === texts.interrupted) {
            notice('');
        }
    }

    var wasPending = false;
    function showProgress(pending) {
        var count = uploader.items.length;
        var done = uploader.having('done').length;
        part('picker').textContent = count ? texts.add : part('picker').dataset.first;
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
        part('retry').hidden = !failed.some(item => item.state === 'failed');
    }

    function canPublish() {
        var choice = fields.blog.selectedOptions ? fields.blog.selectedOptions[0] : fields.blog;
        return choice.dataset.canPublish === 'true';
    }

    function showButtons(pending, missing) {
        var without = missing && !pending && uploader.having('done').length;
        var allowed = canPublish();
        Object.keys(buttons).forEach(kind => {
            buttons[kind].textContent = without ? counted(kind + '_without', missing) : texts[kind];
            buttons[kind].hidden = Boolean(intent) || sending;
        });
        buttons.publish.hidden = buttons.publish.hidden || !allowed;
        buttons.draft.classList.toggle('button-secondary', allowed);
        part('draft-only').hidden = allowed;
        part('wait').hidden = !intent && !sending;
        part('wait-text').textContent = sending ? texts.sending : intent ? texts[intent + '_later'] : '';
        part('cancel').hidden = sending;
        var locked = sending || Boolean(unclear);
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

    /* The photos are on their way again, and so is the post. */
    function resume() {
        if (!interrupted) return;
        intent = interrupted;
        interrupted = null;
        changed();
    }

    function submit(kind) {
        interrupted = null;
        notice('');
        if (!uploader.busy && !uploader.having('done').length) {
            notice(texts.choose_first);
            picker.focus();
        } else if (uploader.busy) {
            intent = kind;
            changed();
            part('cancel').focus();
        } else {
            finish(kind);
        }
    }

    async function finish(kind) {
        var photos = uploader.having('done');
        if (!photos.length) {  // all of them were taken out while the post was waiting
            notice(texts.choose_first);
            return;
        }
        sending = true;
        changed();
        var result = await uploader.post(options.post_url, {
            key: key,
            parent: Number(fields.blog.value),
            title: fields.title.value,
            text: fields.text.value,
            photos: photos.map(item => item.id),
            publish: kind === 'publish',
        });
        if (result.answer && result.answer.url) {
            leaving = true;
            window.location.assign(result.answer.url);
            return;
        }
        sending = false;
        if (result.status === 403) {
            // This says nothing about an earlier attempt without an answer, so unclear stays as it is.
            notice(result.answer ? texts.forbidden_post : texts.logged_out);
        } else if (result.status >= 400 && result.status < 500 && result.answer) {
            unclear = null;
            forget(photos, result.answer);
            notice(window.castPhotos.messages(result.answer));
        } else {
            unclear = kind;
            notice(texts.unclear);
        }
        changed();
    }

    /* Somebody deleted these photos from the library in the meantime. Upload them again. */
    function forget(photos, answer) {
        photos.forEach((item, index) => {
            var errors = (answer.errors || {})['photos.' + index];
            if (!errors) return;
            Object.assign(item, {
                state: 'failed', error: errors[0].message, key: window.castPhotos.uuid(), progress: 0, loggedOut: false,
            });
        });
    }

    picker.addEventListener('change', () => {
        var files = Array.from(picker.files);
        picker.value = '';
        choose(files);
    });
    fields.blog.addEventListener('change', changed);
    buttons.publish.addEventListener('click', () => submit('publish'));
    buttons.draft.addEventListener('click', () => submit('draft'));
    part('retry').addEventListener('click', () => {
        notice('');
        picker.focus();  // the button goes away
        uploader.retry();
        resume();
    });
    form.addEventListener('input', () => { interrupted = null; });
    part('cancel').addEventListener('click', () => {
        intent = null;
        changed();
        buttons[canPublish() ? 'publish' : 'draft'].focus();
    });
    form.addEventListener('submit', event => event.preventDefault());
    form.addEventListener('dragover', event => event.preventDefault());
    form.addEventListener('drop', event => {
        event.preventDefault();
        choose(Array.from(event.dataTransfer.files));
    });
    document.addEventListener('visibilitychange', () => keepAwake(uploader.pending.length > 0));
    window.addEventListener('online', () => {
        // The uploader has started again already.
        if (unclear) submit(unclear);
        else resume();
    });
    window.addEventListener('beforeunload', event => {
        if (leaving || !(uploader.items.length || fields.title.value || fields.text.value)) return;
        event.preventDefault();
        event.returnValue = '';
    });
    // Back from the finished post: start with an empty page, not with the photos of that post.
    window.addEventListener('pageshow', event => {
        if (event.persisted && leaving) window.location.reload();
    });
    changed();
})();
