/* A gallery in the page editor with a button that uploads several photos at once. */
(function() {
    'use strict';

    var blocks = window.wagtailStreamField.blocks;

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
        box.append(input, button, status, problems, retry);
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
            // Insert them together, so that they are in the order in which they were taken.
            if (!pending && ready.length) insert(ready);
            if (pending) {
                status.textContent = window.castPhotos.counted(texts, 'uploading', pending);
            } else {
                status.textContent = added ? window.castPhotos.counted(texts, 'gallery_done', added) : '';
            }
            var failed = uploader.having('failed', 'refused');
            problems.replaceChildren(...failed.map(item => {
                var line = document.createElement('li');
                line.textContent = item.file.name + ': ' + item.error;
                return line;
            }));
            retry.hidden = !uploader.having('failed').length;
        }

        button.addEventListener('click', () => input.click());
        retry.addEventListener('click', () => uploader.retry());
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
