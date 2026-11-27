(function () {
    let lastTrigger = null;

    function getOpenModal() {
        return document.querySelector('.advance-history-modal.is-open');
    }

    function closeModal(modal) {
        if (!modal) {
            return;
        }

        modal.classList.remove('is-open');
        modal.style.display = 'none';
        modal.hidden = true;
        modal.setAttribute('aria-hidden', 'true');
        document.body.classList.remove('advance-history-modal-open');
        if (lastTrigger) {
            lastTrigger.focus();
            lastTrigger = null;
        }
    }

    function openModal(modal, trigger) {
        if (!modal) {
            return;
        }

        lastTrigger = trigger;
        modal.hidden = false;
        modal.style.removeProperty('display');
        modal.classList.add('is-open');
        modal.setAttribute('aria-hidden', 'false');
        document.body.classList.add('advance-history-modal-open');

        const firstInput = modal.querySelector('input:not([type="hidden"]), select, textarea, button');
        if (firstInput) {
            firstInput.focus();
        }
    }

    document.addEventListener('click', function (event) {
        const trigger = event.target.closest('[data-bs-toggle="modal"]');
        if (trigger) {
            const targetSelector = trigger.getAttribute('data-bs-target');
            const modal = targetSelector ? document.querySelector(targetSelector) : null;
            if (!modal) {
                console.error('Advance history modal target was not found:', targetSelector);
                return;
            }
            event.preventDefault();
            openModal(modal, trigger);
            return;
        }

        const dismissButton = event.target.closest('[data-bs-dismiss="modal"]');
        if (dismissButton) {
            closeModal(dismissButton.closest('.advance-history-modal'));
            return;
        }

        if (event.target.classList.contains('advance-history-modal')) {
            closeModal(event.target);
        }
    });

    document.addEventListener('keydown', function (event) {
        if (event.key === 'Escape') {
            closeModal(getOpenModal());
        }
    });
})();
