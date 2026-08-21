/**
 * Tests for the pure-math slice of web/sources/lights/view.js
 * (window.LightsMath) — brightness/kelvin step math and colour-mode
 * capability detection.
 *
 * The view file exposes window.LightsMath at the top, before the
 * browser-dependent LightsView IIFE. We load just that leading slice
 * in a vm sandbox (stubbing only ``window``) so this test doesn't need
 * a DOM or fetch — mirrors the extract-and-run pattern used by
 * test_radio_config.js / test_laser_mapper.js.
 *
 * Run with: node --test tests/unit/js/test_lights_math.js
 */

const { describe, it } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SRC = fs.readFileSync(
    path.join(__dirname, '../../../web/sources/lights/view.js'), 'utf8');

function loadLightsMath() {
    const marker = SRC.indexOf('window.LightsView = (() => {');
    assert.ok(marker > 0, 'expected the window.LightsView IIFE marker in view.js');
    const slice = SRC.slice(0, marker);

    const sandbox = { window: {}, console };
    vm.createContext(sandbox);
    vm.runInContext(slice, sandbox);

    assert.ok(sandbox.window.LightsMath, 'window.LightsMath was not set by the pure-math slice');
    return sandbox.window.LightsMath;
}

const LightsMath = loadLightsMath();

describe('LightsMath.pctFromBrightness', () => {
    it('255 -> 100', () => {
        assert.equal(LightsMath.pctFromBrightness(255), 100);
    });

    it('0 -> 0', () => {
        assert.equal(LightsMath.pctFromBrightness(0), 0);
    });

    it('null/undefined -> 0', () => {
        assert.equal(LightsMath.pctFromBrightness(null), 0);
        assert.equal(LightsMath.pctFromBrightness(undefined), 0);
    });

    it('128 -> ~50', () => {
        assert.equal(LightsMath.pctFromBrightness(128), Math.round(128 / 255 * 100));
    });
});

describe('LightsMath.stepBrightness', () => {
    it('clock direction increases pct', () => {
        const next = LightsMath.stepBrightness(50, 'clock', 10);
        assert.ok(next > 50, `expected > 50, got ${next}`);
    });

    it('counter direction decreases pct', () => {
        const next = LightsMath.stepBrightness(50, 'counter', 10);
        assert.ok(next < 50, `expected < 50, got ${next}`);
    });

    it('clamps at the floor (0)', () => {
        const next = LightsMath.stepBrightness(1, 'counter', 100);
        assert.equal(next, 0);
    });

    it('clamps at the ceiling (100)', () => {
        const next = LightsMath.stepBrightness(99, 'clock', 100);
        assert.equal(next, 100);
    });

    it('accumulates fractional steps rather than rounding per call', () => {
        const next = LightsMath.stepBrightness(50, 'clock', 1);
        assert.notEqual(next, Math.round(next), 'a single low-speed step should not land on a whole number');
        assert.ok(next > 50 && next < 51);
    });

    it('a full 0→100 sweep is about half a turn of the wheel', () => {
        // The wheel emits ~72 events per revolution, and the lights view
        // steps four times as fast as master volume so a lamp takes half
        // a turn. Guard the feel, not the exact number.
        let pct = 0;
        let steps = 0;
        while (pct < 100 && steps < 1000) {
            pct = LightsMath.stepBrightness(pct, 'clock', 10);
            steps++;
        }
        assert.ok(steps > 28 && steps < 45,
            `expected a ~half-turn sweep (28–45 events), got ${steps}`);
    });

    it('steps are non-linear: bigger jumps near 0 than near 100', () => {
        const lowStep = LightsMath.stepBrightness(5, 'clock', 10) - 5;
        const highStep = LightsMath.stepBrightness(95, 'clock', 10) - 95;
        assert.ok(lowStep > highStep, `expected low-pct step (${lowStep}) > high-pct step (${highStep})`);
    });
});

describe('LightsMath.stepKelvin', () => {
    it('right (cooler) steps +250K', () => {
        assert.equal(LightsMath.stepKelvin(3000, 'right', 2000, 6500), 3250);
    });

    it('left (warmer) steps -250K', () => {
        assert.equal(LightsMath.stepKelvin(3000, 'left', 2000, 6500), 2750);
    });

    it('clamps at minK', () => {
        assert.equal(LightsMath.stepKelvin(2100, 'left', 2000, 6500), 2000);
        assert.equal(LightsMath.stepKelvin(2000, 'left', 2000, 6500), 2000);
    });

    it('clamps at maxK', () => {
        assert.equal(LightsMath.stepKelvin(6400, 'right', 2000, 6500), 6500);
        assert.equal(LightsMath.stepKelvin(6500, 'right', 2000, 6500), 6500);
    });
});

describe('LightsMath.supportsBrightness / supportsCt', () => {
    it('dimmable + colour-temp light supports both', () => {
        assert.equal(LightsMath.supportsBrightness(['color_temp']), true);
        assert.equal(LightsMath.supportsCt(['color_temp']), true);
    });

    it('brightness-only light supports brightness but not CT', () => {
        assert.equal(LightsMath.supportsBrightness(['brightness']), true);
        assert.equal(LightsMath.supportsCt(['brightness']), false);
    });

    it('colour (rgb/hs/xy) lights support brightness but not CT', () => {
        for (const mode of ['rgb', 'hs', 'xy', 'rgbw', 'rgbww', 'white']) {
            assert.equal(LightsMath.supportsBrightness([mode]), true, `${mode} should support brightness`);
            assert.equal(LightsMath.supportsCt([mode]), false, `${mode} should not support CT`);
        }
    });

    it('onoff-only light supports neither', () => {
        assert.equal(LightsMath.supportsBrightness(['onoff']), false);
        assert.equal(LightsMath.supportsCt(['onoff']), false);
    });

    it('handles missing/empty modes gracefully', () => {
        assert.equal(LightsMath.supportsBrightness(undefined), false);
        assert.equal(LightsMath.supportsBrightness([]), false);
        assert.equal(LightsMath.supportsCt(undefined), false);
        assert.equal(LightsMath.supportsCt([]), false);
    });
});
