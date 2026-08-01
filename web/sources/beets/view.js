/**
 * Beets Source Preset — iframe-based ArcList browser
 *
 * Browse mode uses softarc/beets.html (ArcList V2). Playing mode shows track
 * info in the standard PLAYING view via the unified router media path.
 *
 * The controller serves two roles (same split as the USB preset):
 * 1. On the browse page (menu/beets): proxies nav/button events to the iframe
 *    via IframeMessenger.
 * 2. On the PLAYING page: sends transport commands straight to the beets
 *    service, which drives MPD.
 */

const _beetsController = (() => {
    const BEETS_URL = () => window.AppConfig?.beetsServiceUrl || 'http://localhost:8782';
    let _playing = false;

    /** Try sending a message to the beets iframe. Returns true if sent. */
    function sendToIframe(type, data) {
        if (!window.IframeMessenger) return false;
        return IframeMessenger.sendToRoute('menu/beets', type, data);
    }

    return {
        // Always true so the source-page path calls handleNavEvent/handleButton
        get isActive() { return true; },

        updateMetadata(data) {
            _playing = (data.state === 'playing' || data.state === 'paused');
        },

        handleNavEvent(data) {
            // false when the iframe isn't mounted (PLAYING page) → menu scroll
            return sendToIframe('nav', { data });
        },

        handleButton(button) {
            if (sendToIframe('button', { button })) return true;
            if (!_playing) return false;
            const cmd = { go: 'toggle', left: 'prev', right: 'next' }[button];
            if (!cmd) return false;
            fetch(`${BEETS_URL()}/command`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ command: cmd }),
            }).catch(() => {});
            return true;
        },
    };
})();

// ── Beets Source Preset ──
window.SourcePresets = window.SourcePresets || {};
window.SourcePresets.beets = {
    controller: _beetsController,
    item: { title: 'BEETS', path: 'menu/beets' },
    after: 'menu/playing',
    view: {
        title: 'BEETS',
        content: '<div id="beets-container" style="width:100%;height:100%;"></div>',
        preloadId: 'preload-beets',
        iframeSrc: 'softarc/beets.html',
        containerId: 'beets-container'
    },

    onAdd() {},

    onMount() {
        if (window.IframeMessenger) {
            IframeMessenger.registerIframe('menu/beets', 'preload-beets');
        }
        // Revive ArcList if it was previously destroy()ed by rescue logic
        try {
            const iframe = document.getElementById('preload-beets');
            const inst = iframe?.contentWindow?.arcListInstance;
            if (inst?.revive) inst.revive();
        } catch (e) { /* iframe not ready */ }
    },

    onRemove() {
        if (window.IframeMessenger) {
            IframeMessenger.unregisterIframe('menu/beets');
        }
    },
};

// Arm the hold-GO context menu on the browse route.
window.ContextMenuRoutes = window.ContextMenuRoutes || [];
if (!window.ContextMenuRoutes.includes('menu/beets')) {
    window.ContextMenuRoutes.push('menu/beets');
}
