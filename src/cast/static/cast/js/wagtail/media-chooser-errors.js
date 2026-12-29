/* What the audio and video choosers show when the server refuses a request.
   The page editor sets the translated texts, see cast.wagtail_hooks. */
window.castMediaChooserError = function(response) {
    var texts = window.castChooserErrors;
    return $('<p class="help-block help-critical" role="alert"></p>')
        .text(response.status === 403 ? texts.forbidden : texts.failed);
};

/* The upload form is longer than the window, so a message can be out of sight above or below the button. */
window.castMediaChooserShowError = function(error) {
    if (error.length) error[0].scrollIntoView({block: 'center'});
};

/* The whole window, if the server refuses to open it. The header is the one of Wagtail's windows:
   the button to close is white and needs its background. */
window.castMediaChooserErrorWindow = function(title, response) {
    return $('<div></div>').append(
        $('<header class="w-header w-header--merged"></header>').append(
            $('<div class="row"></div>').append(
                $('<div class="left"></div>').append(
                    $('<div class="col"></div>').append($('<h1 class="w-header__title"></h1>').text(title))
                )
            )
        ),
        window.castMediaChooserError(response)
    ).html();
};
