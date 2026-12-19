/**
 * Tests for ArcList's animation loop (web/softarc/script-v2.js).
 *
 * The loop used to run at 60 Hz for as long as a list existed, moving or not.
 * On a BS5 with three lists loaded that was ~180 idle callbacks a second, each
 * forcing a style pass. It also had no guard against being started twice:
 * drillDown, goBack and _drillIntoPage all resume in `finally`, so when a
 * goBack aborts a running drillDown both resume, and the first loop's frame id
 * was overwritten - a loop nothing could cancel any more.
 *
 * Now there is one loop per list, it parks once the list has settled and its
 * last position is drawn, and any write to targetIndex wakes it. Pausing (for
 * a drill animation) and destroy() still stop it for good.
 *
 * Run with: node --test tests/unit/js/test_arclist_loop.js
 */

const { describe, it, beforeEach } = require('node:test');
const assert = require('node:assert/strict');

const { ArcList } = require('../../../web/softarc/script-v2.js');

// ── Manual frame clock ────────────────────────────────────────────────────
// The loop throttles render() on Date.now(), so time has to pass between
// frames as it does on a 60 Hz panel.
let queue, nextId, now;
globalThis.requestAnimationFrame = cb => { const id = ++nextId; queue.push({ id, cb }); return id; };
globalThis.cancelAnimationFrame = id => { queue = queue.filter(f => f.id !== id); };
Date.now = () => now;

function runFrames(max = 200) {
    let n = 0;
    while (queue.length && n < max) {
        now += 17;
        const batch = queue; queue = [];
        batch.forEach(f => f.cb(now));
        n++;
    }
    return n;
}

function makeList() {
    const list = Object.create(ArcList.prototype);
    list.currentIndex = 0;
    list.targetIndex = 0;          // no loop yet: must not schedule anything
    list.SCROLL_SPEED = 0.5;
    list.isAnimating = false;
    list.renders = 0;
    list.render = function () { this.renders++; };
    list.updateCounter = () => {};
    list.checkForSelectionClick = () => {};
    return list;
}

beforeEach(() => { queue = []; nextId = 0; now = 1e6; });

describe('ArcList animation loop', () => {
    it('schedules nothing before the loop is started', () => {
        const list = makeList();
        list.targetIndex = 4;
        assert.equal(queue.length, 0);
    });

    it('runs one loop however often it is started', () => {
        const list = makeList();
        list.targetIndex = 3;
        list.startAnimation();
        list.startAnimation();
        list._resumeAnimation = ArcList.prototype._resumeAnimation;
        list.setupSnapTimer = () => {};
        list._resumeAnimation();
        assert.equal(queue.length, 1);
    });

    it('parks once it has settled and drawn the final position', () => {
        const list = makeList();
        list.targetIndex = 3;
        list.startAnimation();
        const frames = runFrames();
        assert.ok(frames < 200, 'loop never parked');
        assert.equal(queue.length, 0);
        assert.equal(list.animationFrame, null);
        assert.equal(list.currentIndex, 3);
        assert.ok(list.renders > 0);
    });

    it('parks at once when there is nothing to do', () => {
        const list = makeList();
        list.startAnimation();
        assert.equal(queue.length, 0);
    });

    it('is woken by a write to targetIndex, on the next frame', () => {
        const list = makeList();
        list.startAnimation();
        runFrames();
        list.targetIndex = 5;
        // Not inside the write: nothing has moved yet, but the loop counts as
        // live, so handleNavFromParent eases rather than jumping.
        assert.equal(list.currentIndex, 0);
        assert.notEqual(list.animationFrame, null);
        assert.equal(queue.length, 1);
        runFrames();
        assert.equal(list.currentIndex, 5);
        assert.equal(queue.length, 0);
    });

    it('eases towards the target rather than jumping', () => {
        const list = makeList();
        list.startAnimation();
        list.targetIndex = 8;
        runFrames(2);
        assert.ok(list.currentIndex > 0 && list.currentIndex < 8, `at ${list.currentIndex}`);
    });

    it('stays stopped while paused for a drill animation', () => {
        const list = makeList();
        list.startAnimation();
        list._pauseAnimation();
        list.targetIndex = 7;
        assert.equal(queue.length, 0);
        assert.equal(list.animationFrame, null);
    });

    it('stays stopped after destroy()', () => {
        const list = makeList();
        list.startAnimation();
        list.destroy();
        list.targetIndex = 2;
        assert.equal(queue.length, 0);
    });

    it('cancels a pending wake when paused', () => {
        const list = makeList();
        list.startAnimation();
        list.targetIndex = 6;           // wake scheduled
        list._pauseAnimation();
        assert.equal(queue.length, 0);
        assert.equal(list.currentIndex, 0);
    });
});
