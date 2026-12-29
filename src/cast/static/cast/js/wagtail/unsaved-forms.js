// The transcript page has several forms, and each saves only itself. Ask before a link
// or the submission of another form drops what is still unsaved. The template marks a form
// that the server refused, because its choices are shown again but not saved.
(function() {
    var submitted = null;

    document.addEventListener('input', function(event) {
        var form = event.target.form;
        if (form && form.method === 'post') form.setAttribute('data-cast-unsaved', '');
    });
    document.addEventListener('submit', function(event) {
        if (!event.defaultPrevented) submitted = event.target;
    });
    window.addEventListener('beforeunload', function(event) {
        var unsaved = Array.from(document.querySelectorAll('form[data-cast-unsaved]'));
        var lost = unsaved.some(function(form) { return form !== submitted; });
        // The editor may stay, and then the submitted form is unsaved as well.
        submitted = null;
        if (!lost) return;
        event.preventDefault();
        event.returnValue = '';
    });
})();
