/**
 * B&O Radio Source Preset — iframe-based ArcList browser
 *
 * Browse mode uses softarc/beoradio.html (one flat list of the speaker's own
 * radio favourites). Playing mode shows station info in the standard PLAYING
 * view, fed by the BeoPlay player's WebSocket sync.
 *
 * Same controller split as the Beotone preset:
 * 1. On the browse page (menu/beoradio): proxies nav/button events to the
 *    iframe via IframeMessenger.
 * 2. On the PLAYING page: sends transport commands to the beoradio source,
 *    which forwards them to the BeoPlay player service.
 */

const _beoradioController = (() => {
    const BEORADIO_URL = () => window.AppConfig?.beoradioServiceUrl || 'http://localhost:8786';
    let _playing = false;

    function sendToIframe(type, data) {
        if (!window.IframeMessenger) return false;
        return IframeMessenger.sendToRoute('menu/beoradio', type, data);
    }

    async function sendCommand(command, params = {}) {
        try {
            const resp = await fetch(`${BEORADIO_URL()}/command`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ command, ...params }),
            });
            return await resp.json();
        } catch (e) {
            console.warn(`[BEORADIO] ${command} failed:`, e.message);
            return null;
        }
    }

    return {
        get isActive() { return true; },

        updateMetadata(data) {
            _playing = (data.state === 'playing' || data.state === 'paused');
        },

        // IframeMessenger wraps nav payloads as { data } — sending the bare
        // object leaves the arc list with nothing to scroll on.
        handleNavEvent(data) {
            return sendToIframe('nav', { data });
        },

        // Named handleButton (not handleButtonEvent) and keyed `button`:
        // that is the contract hardware-input.js dispatches on, and the
        // shape the arc list unpacks on the other side.
        handleButton(button) {
            if (sendToIframe('button', { button })) return true;
            if (!_playing) return false;
            // On PLAYING: step through the favourites, since a live stream
            // has no tracks to skip within.
            const cmd = { go: 'toggle', play: 'toggle', pause: 'toggle',
                          left: 'prev', right: 'next' }[button];
            if (!cmd) return false;
            sendCommand(cmd);
            return true;
        },
    };
})();

window.SourcePresets = window.SourcePresets || {};
window.SourcePresets.beoradio = {
    controller: _beoradioController,
    item: { title: 'RADIO', path: 'menu/beoradio' },
    after: 'menu/playing',
    view: {
        title: 'RADIO',
        content: '<div id="beoradio-container" style="width:100%;height:100%;"></div>',
        preloadId: 'preload-beoradio',
        iframeSrc: 'softarc/beoradio.html',
        containerId: 'beoradio-container'
    },

    onAdd() {},

    onMount() {
        if (window.IframeMessenger) {
            IframeMessenger.registerIframe('menu/beoradio', 'preload-beoradio');
        }
        try {
            const iframe = document.getElementById('preload-beoradio');
            const inst = iframe?.contentWindow?.arcListInstance;
            if (inst?.revive) inst.revive();
        } catch (e) { /* iframe not ready */ }
    },

    onRemove() {
        if (window.IframeMessenger) {
            IframeMessenger.unregisterIframe('menu/beoradio');
        }
    },
};

// Arm the hold-GO context menu on the browse route. The Set is created by
// hardware-input.js, which is the code that reads it.
window.ContextMenuRoutes?.add('menu/beoradio');
