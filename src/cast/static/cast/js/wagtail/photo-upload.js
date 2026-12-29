/* Uploads many photos one by one, for the page "Post photos" and the galleries of the page editor.
   Every photo has a key of its own. The server stores a key only once, so repeating is always safe. */
window.castPhotos = (function() {
    'use strict';

    var PARALLEL = 2;
    var TRIES = 3;
    // The time of recording is at the beginning of a JPEG and of most HEIC files.
    var HEAD = 256 * 1024;
    var THUMBNAIL = 360;

    function uuid() {
        var bytes = crypto.getRandomValues(new Uint8Array(16));
        bytes[6] = (bytes[6] & 0x0f) | 0x40;
        bytes[8] = (bytes[8] & 0x3f) | 0x80;
        var hex = Array.from(bytes, function(byte) { return byte.toString(16).padStart(2, '0'); }).join('');
        return hex.replace(/^(.{8})(.{4})(.{4})(.{4})(.{12})$/, '$1-$2-$3-$4-$5');
    }

    /* The texts for one and for several, see photo_texts() in cast/views/photos.py. */
    function counted(texts, name, count) {
        return count === 1 ? texts[name + '_one'] : texts[name].replace('%s', count);
    }

    function readExif(view) {
        var start = -1;
        for (var i = 0; i + 14 < view.byteLength; i++) {
            // "Exif", two zeros, and the byte order of the TIFF that follows
            if (view.getUint32(i) === 0x45786966 && view.getUint16(i + 4) === 0
                && (view.getUint16(i + 6) === 0x4949 || view.getUint16(i + 6) === 0x4d4d)) {
                start = i + 6;
                break;
            }
        }
        if (start < 0) return null;
        var little = view.getUint16(start) === 0x4949;
        function entry(directory, wanted) {
            var count = view.getUint16(directory, little);
            for (var i = 0; i < count; i++) {
                var position = directory + 2 + i * 12;
                if (view.getUint16(position, little) === wanted) return position;
            }
            return -1;
        }
        function text(position) {
            if (position < 0) return '';
            var length = view.getUint32(position + 4, little);
            var from = length > 4 ? start + view.getUint32(position + 8, little) : position + 8;
            var result = '';
            for (var i = 0; i < Math.min(length, 32); i++) result += String.fromCharCode(view.getUint8(from + i));
            return result;
        }
        var pointer = entry(start + view.getUint32(start + 4, little), 0x8769);
        if (pointer < 0) return null;
        var details = start + view.getUint32(pointer + 8, little);
        var match = text(entry(details, 0x9003)).match(/^(\d{4}):(\d\d):(\d\d) (\d\d):(\d\d):(\d\d)/);
        if (!match) return null;
        var part = match.map(Number);
        var fraction = Number('0.' + (text(entry(details, 0x9291)).match(/^\d+/) || '0'));
        var time = [part[1], part[2] - 1, part[3], part[4], part[5], part[6]];
        // Without an offset from UTC it is the time of the clock on the wall, wherever that was.
        var offset = text(entry(details, 0x9011)).match(/^([+-])(\d\d):(\d\d)/);
        var seconds = offset
            ? Date.UTC(...time) - Number(offset[1] + '1') * (offset[2] * 60 + Number(offset[3])) * 60000
            : new Date(...time).getTime();
        return seconds + fraction * 1000;
    }

    /* When the photo was taken, in milliseconds, or null. */
    async function takenAt(file) {
        try {
            return readExif(new DataView(await file.slice(0, HEAD).arrayBuffer()));
        } catch (error) {
            return null;  // a damaged file; the server will say so
        }
    }

    /* A picture for the case that the page is loaded again and the browser has no access to the file any more. */
    function preview(canvas) {
        var small = document.createElement('canvas');
        small.width = 160;
        small.height = Math.round(160 * canvas.height / canvas.width);
        small.getContext('2d').drawImage(canvas, 0, 0, small.width, small.height);
        return small.toDataURL('image/jpeg', 0.7);
    }

    /* A small picture. Thirty photos in full size are too much for the memory of a phone. */
    async function drawThumbnail(file, canvas) {
        var bitmap = await createImageBitmap(file, {resizeWidth: THUMBNAIL, resizeQuality: 'medium'});
        canvas.width = bitmap.width;
        canvas.height = bitmap.height;
        canvas.getContext('2d').drawImage(bitmap, 0, 0);
        bitmap.close();
    }

    /* Without the date of the file: phones make a new file every time somebody chooses the photo. */
    function identity(item) {
        return [item.file.name, item.file.size, item.recorded].join('/');
    }

    /* An answer that does not come at all must not keep anybody waiting for ever. */
    async function answerTo(url, options, patience) {
        var control = new AbortController();
        var timer = setTimeout(() => control.abort(), patience);
        try {
            var response = await fetch(url, Object.assign({credentials: 'same-origin', signal: control.signal}, options));
            return {status: response.status, text: await response.text()};
        } finally {
            clearTimeout(timer);
        }
    }

    /* options: page_url, upload_url and texts from photo_script_options(), token, account that began this if
       it is known, data() with further fields of the request, onChange(). */
    class Uploader {
        constructor(options) {
            this.pause = 2000;
            this.patience = {sending: 60000, answer: 300000, post: 60000};
            Object.assign(this, options);
            this.items = [];
            this.reading = 0;  // photos in add() whose time is not known yet
            window.addEventListener('online', () => this.reconnected());
        }

        reconnected() { this.retry(); }

        /* Returns the new photos; the ones that are there already are left out. One that was refused is replaced. */
        async add(files) {
            this.reading += files.length;
            this.onChange();
            var chosen = await Promise.all(Array.from(files, async file => ({
                file: file, key: uuid(), recorded: await takenAt(file), state: 'waiting', progress: 0, tries: 0,
            })));
            this.reading -= files.length;
            var refused = new Map(this.having('refused').map(item => [identity(item), item]));
            chosen.forEach(item => {
                var old = refused.get(identity(item));
                if (!old) return;
                // The server may have it already, although the answer never arrived.
                if (old.lost) item.key = old.key;
                this.items = this.items.filter(other => other !== old);
            });
            var known = new Set(this.items.map(identity));
            var items = chosen.filter(item => {
                var name = identity(item);
                return !known.has(name) && known.add(name);
            });
            var time = item => item.recorded || item.file.lastModified;
            this.items = this.items.concat(items).sort(
                (a, b) => time(a) - time(b) || a.file.name.localeCompare(b.file.name, undefined, {numeric: true})
            );
            this.next();
            return items;
        }

        having(...states) {
            return this.items.filter(item => states.includes(item.state));
        }

        get pending() { return this.having('waiting', 'pausing', 'uploading'); }

        get busy() { return this.reading > 0 || this.pending.length > 0; }

        next() {
            for (var item of this.having('waiting')) {
                if (this.having('uploading').length >= PARALLEL) break;
                this.send(item);
            }
            this.onChange();
        }

        /* Try the photos again that failed for a reason that may be gone. */
        retry() {
            this.having('failed').forEach(item => Object.assign(item, {state: 'waiting', tries: 0, error: ''}));
            this.next();
        }

        remove(item) {
            this.items = this.items.filter(other => other !== item);
            if (item.xhr) item.xhr.abort();
            this.next();
        }

        send(item) {
            if (this.max_size && item.file.size > this.max_size) {
                Object.assign(item, {state: 'refused', error: this.too_big});
                return;
            }
            var xhr = item.xhr = new XMLHttpRequest();
            var body = new FormData();
            var fields = Object.assign({key: item.key, title: item.file.name.replace(/\.[^.]+$/, '')}, this.data());
            if (this.account) fields.account = this.account;
            Object.keys(fields).forEach(name => body.append(name, fields[name]));
            body.append('file', item.file);
            // A phone that loses its network often says nothing at all.
            var timer;
            var expect = patience => {
                clearTimeout(timer);
                timer = setTimeout(() => xhr.abort(), patience);
            };
            Object.assign(item, {state: 'uploading', progress: 0});
            xhr.open('POST', this.upload_url);
            xhr.setRequestHeader('X-CSRFToken', this.token);
            xhr.setRequestHeader('X-Requested-With', 'XMLHttpRequest');
            xhr.setRequestHeader('Accept', 'application/json');
            xhr.upload.addEventListener('progress', event => {
                expect(this.patience.sending);
                item.progress = event.loaded / event.total;
                this.onChange();
            });
            xhr.upload.addEventListener('load', () => expect(this.patience.answer));
            xhr.addEventListener('loadend', () => {
                clearTimeout(timer);
                item.xhr = null;
                if (this.items.includes(item)) this.settle(item, xhr);
            });
            expect(this.patience.sending);
            xhr.send(body);
        }

        async settle(item, xhr) {
            var answer = parse(xhr.responseText);
            if (xhr.status >= 200 && xhr.status < 300 && answer) {
                Object.assign(item, {state: 'done', progress: 1, id: answer.id, chooser: answer.chooser});
                this.account = this.account || answer.account;
            } else if (isOtherAccount(answer)) {
                Object.assign(item, {state: 'failed', error: this.texts.other_account, loggedOut: true});
            } else if ((xhr.status === 400 || xhr.status === 409) && answer) {
                Object.assign(item, {state: 'refused', error: messages(answer)});
            } else if (xhr.status === 413) {
                Object.assign(item, {state: 'refused', error: this.too_big || this.texts.server});
            } else if (xhr.status === 403 && answer && answer.code) {
                Object.assign(item, {state: 'refused', error: this.texts.forbidden});
            } else if (xhr.status === 403) {
                await this.renew(item);
            } else {
                this.postpone(item, xhr.status ? this.texts.server : this.texts.network);
            }
            this.next();
        }

        /* The session has ended, or somebody logged in again in another tab. */
        async renew(item) {
            item.state = 'pausing';
            var renewed;
            try {
                renewed = item.tries < TRIES && await this.refreshToken();
            } catch (error) {
                this.postpone(item, this.texts.network);
                return;
            }
            item.tries += 1;
            Object.assign(item, renewed ? {state: 'waiting'} : {
                state: 'failed', error: this.texts.logged_out, loggedOut: true,
            });
        }

        postpone(item, error) {
            item.tries += 1;
            if (item.tries >= TRIES || !navigator.onLine) {
                Object.assign(item, {state: 'failed', error: error, loggedOut: false});
                return;
            }
            item.state = 'pausing';
            setTimeout(() => {
                if (item.state === 'pausing') item.state = 'waiting';
                this.next();
            }, this.pause * item.tries);
        }

        /* Returns whether somebody is logged in. It may be somebody else, which the server notices. */
        async refreshToken() {
            var response = await answerTo(this.page_url, {}, this.patience.post);
            var page = new DOMParser().parseFromString(response.text, 'text/html');
            var field = page.querySelector('[data-photos-token] [name=csrfmiddlewaretoken]');
            if (field) this.token = field.value;
            return Boolean(field);
        }

        /* Send JSON. The status is 0 if nobody knows whether the server did something. */
        async post(url, data) {
            for (var attempt = 0; ; attempt++) {
                try {
                    var response = await answerTo(url, {
                        method: 'POST',
                        headers: {
                            'Content-Type': 'application/json',
                            'Accept': 'application/json',
                            'X-CSRFToken': this.token,
                            'X-Requested-With': 'XMLHttpRequest',
                        },
                        body: JSON.stringify(Object.assign({account: this.account}, data)),
                    }, this.patience.post);
                    var answer = parse(response.text);
                    if (response.status !== 403 || (answer && answer.code) || attempt) {
                        return {status: response.status, answer: answer};
                    }
                    if (!await this.refreshToken()) return {status: 403, answer: null};
                } catch (error) {
                    return {status: 0, answer: null};
                }
            }
        }
    }

    function parse(text) {
        try {
            return JSON.parse(text);
        } catch (error) {
            return null;
        }
    }

    function isOtherAccount(answer) {
        return Boolean(answer) && answer.code === 'other_account';
    }

    /* The texts in an answer of the editor API. */
    function messages(answer) {
        var errors = Object.values(answer.errors || {}).flat().map(error => error.message);
        return Array.from(new Set(errors)).join(' ') || answer.detail || '';
    }

    return {Uploader, counted, drawThumbnail, isOtherAccount, messages, preview, takenAt, uuid};
})();
