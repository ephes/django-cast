function createAudioChooser(id) {
    let chooserElement = $('#' + id + '-chooser');
    let audioTitle = chooserElement.find('.title');
    let input = $('#' + id);
    let editLink = chooserElement.find('[data-chooser-edit-link], .edit-link');

    let state = null;

    /* define public API functions for the chooser */
    const chooser = {
        getState: () => state,
        getValue: () => state && state.id,
        setState: (newState) => {
            if (newState == null) {
                input.val('');
                audioTitle.text('');
                editLink.removeAttr('href').attr('hidden', '');
                chooserElement.addClass('blank');
                state = null;
                return;
            }
            input.val(newState.id);
            audioTitle.text(newState.title);
            editLink.attr('href', newState.edit_url).removeAttr('hidden');
            chooserElement.removeClass('blank');
            state = newState;
        },
        openChooserModal: () => {
            // eslint-disable-next-line no-undef, new-cap
            const modal = ModalWorkflow({
                url: window.chooserUrls.audioChooser,
                // eslint-disable-next-line no-undef
                onload: AUDIO_CHOOSER_MODAL_ONLOAD_HANDLERS,
                responses: {
                    audioChosen: (result) => {
                        setUserState(result);
                    },
                },
                // Without this, Wagtail ignores the error and leaves the button disabled.
                onError: (response) => {
                    const title = chooserElement.find('.unchosen').text().trim();
                    modal.loadBody({html: window.castMediaChooserErrorWindow(title, response)});
                },
            });
        },
        getTextLabel: (opts) => {
            if (!audioTitle.text()) return '';
            let maxLength = opts && opts.maxLength,
                result = audioTitle.text();
            if (maxLength && result.length > maxLength) {
                return result.substring(0, maxLength - 1) + '…';
            }
            return result;
        },
        focus: function() {
            $('.action-choose', chooserElement).focus();
        }
    };

    function setUserState(newState) {
        const previousValue = input.val();
        chooser.setState(newState);
        if (input.val() !== previousValue) {
            input[0].dispatchEvent(new Event('change', {bubbles: true}));
        }
    }

    $('.action-choose, [data-chooser-action-choose]', chooserElement).on('click', function() {
        chooser.openChooserModal();
    });

    $('.action-clear, [data-chooser-action-clear]', chooserElement).on('click', function() {
        setUserState(null);
    });

    return chooser;
}
