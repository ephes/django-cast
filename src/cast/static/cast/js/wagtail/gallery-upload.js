/* A gallery in the page editor with a button that uploads several photos at once. */
(function() {
    'use strict';

    var blocks = window.wagtailStreamField.blocks;

    var galleries = [];

    /* Saving leaves the page, and with it the photos that are still on their way. This has to come before the click
       reaches Wagtail, which then turns the button off for a while. Its autosave stays on the page and goes on. */
    window.addEventListener('click', event => {
        var save = event.target.closest('button, input');
        if (!save || save.type !== 'submit' || !save.form) return;
        var waiting = galleries.filter(gallery => save.form.contains(gallery.box) && gallery.unsaved());
        if (!waiting.length) return;
        var count = waiting.reduce((sum, gallery) => sum + gallery.unsaved(), 0);
        if (window.confirm(window.castPhotos.counted(waiting[0].texts, 'gallery_unsaved', count))) return;
        event.preventDefault();
        event.stopImmediatePropagation();
        waiting[0].box.scrollIntoView({block: 'center'});
    }, true);

    function isEmpty(child) {
        var value = child.getState().value;
        return !value.image && !value.caption;
    }

    function addUpload(gallery, options) {
        var texts = options.texts;
        var box = document.createElement('div');
        box.className = 'cast-gallery-upload';
        var input = document.createElement('input');
        Object.assign(input, {type: 'file', multiple: true, accept: options.accept, hidden: true});
        var button = document.createElement('button');
        Object.assign(button, {type: 'button', className: 'button button-secondary', textContent: texts.gallery_add});
        var status = document.createElement('p');
        status.setAttribute('role', 'status');
        var problems = document.createElement('ul');
        problems.className = 'cast-photos__problems';
        var retry = document.createElement('button');
        Object.assign(retry, {type: 'button', className: 'button button-secondary', textContent: texts.retry, hidden: true});
        var without = document.createElement('button');
        Object.assign(without, {type: 'button', className: 'button button-secondary', hidden: true});
        box.append(input, button, status, problems, retry, without);
        gallery.container[0].append(box);

        var added = 0;
        var uploader = new window.castPhotos.Uploader(Object.assign({}, options, {
            token: window.wagtailConfig.CSRF_TOKEN,
            data: () => ({chooser: 1}),
            onChange: show,
        }));

        function insert(items) {
            for (var i = gallery.children.length - 1; i >= 0; i--) {
                if (isEmpty(gallery.children[i])) gallery.deleteBlock(i);
            }
            items.forEach(item => {
                gallery.insert(
                    {image: item.chooser, caption: ''}, gallery.children.length, {id: window.castPhotos.uuid()}
                );
                item.state = 'inserted';
            });
            added += items.length;
        }

        function show() {
            var pending = uploader.pending.length;
            var ready = uploader.having('done');
            var missing = uploader.having('failed').length;
            // Insert them together, so that they are in the order in which they were taken. A photo that may still
            // come holds the others back until the person decides to do without it.
            if (!uploader.busy && !missing && ready.length) {
                insert(ready);
                ready = [];
            }
            if (pending) {
                status.textContent = window.castPhotos.counted(texts, 'uploading', pending);
            } else if (ready.length) {
                status.textContent = texts.gallery_held;
            } else {
                status.textContent = added ? window.castPhotos.counted(texts, 'gallery_done', added) : '';
            }
            var failed = uploader.having('failed', 'refused');
            problems.replaceChildren(...failed.map(item => {
                var line = document.createElement('li');
                line.textContent = item.file.name + ': ' + item.error;
                return line;
            }));
            retry.hidden = !missing;
            without.hidden = pending > 0 || !missing || !ready.length;
            without.textContent = window.castPhotos.counted(texts, 'gallery_without', missing);
        }

        /* Photos that the person has chosen here and that saving the page would leave out. */
        function unsaved() {
            return box.closest('[aria-hidden="true"]') ? 0  // the block was deleted
                : uploader.reading + uploader.pending.length + uploader.having('done', 'failed').length;
        }
        galleries.push({box: box, texts: texts, unsaved: unsaved});

        button.addEventListener('click', () => input.click());
        retry.addEventListener('click', () => uploader.retry());
        without.addEventListener('click', () => {
            uploader.items = uploader.items.filter(item => item.state !== 'failed');
            show();
            button.focus();
        });
        input.addEventListener('change', () => {
            var files = Array.from(input.files);
            input.value = '';
            added = 0;
            // A photo that is in the gallery already may be taken out there and chosen again here.
            uploader.items = uploader.items.filter(item => !['inserted', 'refused'].includes(item.state));
            uploader.add(files);
        });
    }

    class GalleryBlockDefinition extends blocks.ListBlockDefinition {
        render(...args) {
            var gallery = super.render(...args);
            var options = document.getElementById('cast-gallery-upload');
            if (options) addUpload(gallery, JSON.parse(options.textContent));
            return gallery;
        }
    }
    window.telepath.register('cast.blocks.GalleryBlock', GalleryBlockDefinition);
})();
