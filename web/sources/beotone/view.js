/**
 * Beotone Source Preset — iframe-based ArcList browser
 *
 * Browse mode uses softarc/beotone.html. Playing mode shows track info in
 * the standard PLAYING view, fed by the Beotone player's WebSocket sync.
 *
 * Same controller split as the USB preset:
 * 1. On the browse page (menu/beotone): proxies nav/button events to the
 *    iframe via IframeMessenger.
 * 2. On the PLAYING page: sends transport commands to the Beotone source,
 *    which forwards them to the player service.
 */

const _beotoneController = (() => {
    const BEOTONE_URL = () => window.AppConfig?.beotoneServiceUrl || 'http://localhost:8783';
    let _playing = false;

    function sendToIframe(type, data) {
        if (!window.IframeMessenger) return false;
        return IframeMessenger.sendToRoute('menu/beotone', type, data);
    }

    return {
        get isActive() { return true; },

        updateMetadata(data) {
            _playing = (data.state === 'playing' || data.state === 'paused');
        },

        handleNavEvent(data) {
            return sendToIframe('nav', { data });
        },

        handleButton(button) {
            if (sendToIframe('button', { button })) return true;
            if (!_playing) return false;
            const cmd = { go: 'toggle', left: 'prev', right: 'next' }[button];
            if (!cmd) return false;
            fetch(`${BEOTONE_URL()}/command`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ command: cmd }),
            }).catch(() => {});
            return true;
        },
    };
})();

// ── Beotone Source Preset ──
window.SourcePresets = window.SourcePresets || {};
window.SourcePresets.beotone = {
    controller: _beotoneController,
    item: { title: 'BEOTONE', path: 'menu/beotone' },
    after: 'menu/playing',
    view: {
        title: 'BEOTONE',
        content: '<div id="beotone-container" style="width:100%;height:100%;"></div>',
        preloadId: 'preload-beotone',
        iframeSrc: 'softarc/beotone.html',
        containerId: 'beotone-container'
    },

    onAdd() {},

    onMount() {
        if (window.IframeMessenger) {
            IframeMessenger.registerIframe('menu/beotone', 'preload-beotone');
        }
        try {
            const iframe = document.getElementById('preload-beotone');
            const inst = iframe?.contentWindow?.arcListInstance;
            if (inst?.revive) inst.revive();
        } catch (e) { /* iframe not ready */ }
    },

    onRemove() {
        if (window.IframeMessenger) {
            IframeMessenger.unregisterIframe('menu/beotone');
        }
    },
};

// Arm the hold-GO context menu on the browse route.
window.ContextMenuRoutes = window.ContextMenuRoutes || [];
if (!window.ContextMenuRoutes.includes('menu/beotone')) {
    window.ContextMenuRoutes.push('menu/beotone');
}
