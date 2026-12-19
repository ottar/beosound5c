/**
 * Tests for ArcList keeping its rows across a scroll (web/softarc/script-v2.js).
 *
 * render() used to keep rows only when the window had not moved at all. One
 * step of the wheel shifts every visible item by one position, so the next
 * render tore down all nine rows and built nine new ones: new elements, new
 * layers, every image requested again. On a Pi 4 that was about nine new rows
 * per row scrolled.
 *
 * Now render() keeps every row whose item is still visible and unchanged and
 * builds only the one coming into view. Two details matter and are pinned
 * here: rows overlap towards the ends of the arc, so a new row must go in at
 * its place in drawing order; and rows a drill-down or back animation has
 * taken over must not be reused.
 *
 * Run with: node --test tests/unit/js/test_arclist_row_reuse.js
 */

const { describe, it } = require('node:test');
const assert = require('node:assert/strict');

const { ArcList } = require('../../../web/softarc/script-v2.js');

// ── Minimal DOM ───────────────────────────────────────────────────────────
// Only what render() touches: a container with ordered children, and rows
// with dataset/classList/style.

class FakeRow {
    constructor(item, sig) {
        this.dataset = { itemId: String(item.id), itemSig: sig };
        this.style = { setProperty(name, value) { this[name] = value; } };
        this._classes = new Set(['arc-item']);
        this.classList = {
            add: (...c) => c.forEach(x => this._classes.add(x)),
            remove: (...c) => c.forEach(x => this._classes.delete(x)),
            contains: (c) => this._classes.has(c),
        };
        this._name = { classList: { add() {}, remove() {} } };
        this.parent = null;
    }
    querySelector() { return this._name; }
    remove() {
        const kids = this.parent.children;
        kids.splice(kids.indexOf(this), 1);
        this.parent = null;
    }
}

class FakeContainer {
    constructor() { this.children = []; }
    querySelectorAll() { return this.children.filter(c => !c.classList.contains('breadcrumb')); }
    insertBefore(el, ref) {
        const at = ref ? this.children.indexOf(ref) : -1;
        if (at < 0) this.children.push(el); else this.children.splice(at, 0, el);
        el.parent = this;
        return el;
    }
}

function makeList(items) {
    const list = Object.create(ArcList.prototype);
    list.items = items;
    list.currentIndex = 0;
    list.isAnimating = false;
    list._inPageView = false;
    list.container = new FakeContainer();
    list.updateCounter = () => {};
    list.built = [];
    list._createRow = function (item) {
        const row = new FakeRow(item, this._itemSignature(item));
        this.built.push(item.id);
        return row;
    };
    // Same window as ArcMath.getVisibleItems: four either side, sorted top to bottom.
    list.getVisibleItems = function () {
        const out = [];
        for (let rel = -4; rel <= 4; rel++) {
            const index = Math.round(this.currentIndex) + rel;
            if (index < 0 || index >= this.items.length) continue;
            out.push({ ...this.items[index], index, relativePosition: rel, x: 0, y: rel * 100, scale: 1 });
        }
        return out;
    };
    return list;
}

const ITEMS = Array.from({ length: 30 }, (_, i) => ({ id: `album/${i}`, name: `Album ${i}`, image: `a${i}.jpg` }));
const ids = list => list.container.children.map(r => r.dataset.itemId);
const range = (from, to) => Array.from({ length: to - from + 1 }, (_, i) => `album/${from + i}`);

function renderedAt(list, index) {
    list.currentIndex = index;
    list.built = [];
    list.render();
    return list;
}

describe('ArcList keeps rows across a scroll', () => {
    it('builds one row per step and keeps the other eight', () => {
        const list = renderedAt(makeList(ITEMS), 10);
        assert.equal(list.built.length, 9);
        const before = new Map(list.container.children.map(r => [r.dataset.itemId, r]));

        renderedAt(list, 11);
        assert.deepEqual(list.built, ['album/15']);
        for (const id of range(7, 14)) {
            assert.equal(list.container.children.find(r => r.dataset.itemId === id), before.get(id), id);
        }
    });

    it('updates in place without building anything when the window has not moved', () => {
        const list = renderedAt(makeList(ITEMS), 10);
        renderedAt(list, 10);
        assert.deepEqual(list.built, []);
    });

    it('appends a row coming in at the bottom', () => {
        const list = renderedAt(makeList(ITEMS), 10);
        renderedAt(list, 11);
        assert.deepEqual(ids(list), range(7, 15));
    });

    it('puts a row coming in at the top in front, so it is drawn behind the next one', () => {
        const list = renderedAt(makeList(ITEMS), 10);
        renderedAt(list, 9);
        assert.deepEqual(list.built, ['album/5']);
        assert.deepEqual(ids(list), range(5, 13));
    });

    it('keeps drawing order over a long scroll both ways', () => {
        const list = renderedAt(makeList(ITEMS), 10);
        for (const i of [11, 13, 16, 15, 12, 8, 9]) renderedAt(list, i);
        assert.deepEqual(ids(list), range(5, 13));
    });

    it('leaves breadcrumbs alone', () => {
        const list = makeList(ITEMS);
        const crumb = new FakeRow({ id: 'artists' }, '');
        crumb.classList.add('breadcrumb');
        list.container.insertBefore(crumb, null);
        renderedAt(list, 10);
        renderedAt(list, 11);
        assert.equal(list.container.children[0], crumb);
    });

    it('rebuilds only the row whose contents changed', () => {
        const items = ITEMS.map(i => ({ ...i }));
        const list = renderedAt(makeList(items), 10);
        const old = list.container.children.find(r => r.dataset.itemId === 'album/10');
        items[10].name = 'Album 10 (Remastered)';
        renderedAt(list, 10);
        assert.deepEqual(list.built, ['album/10']);
        assert.notEqual(list.container.children.find(r => r.dataset.itemId === 'album/10'), old);
        assert.deepEqual(ids(list), range(6, 14));
    });

    for (const [what, takeOver] of [
        ['on its way out after BACK', r => r.classList.add('track-exit')],
        ['hidden by a drill-down', r => r.classList.add('parent-hidden')],
        ['carrying an animation transition', r => { r.style.transition = 'opacity 300ms ease'; }],
    ]) {
        it(`does not reuse a row ${what}`, () => {
            const list = renderedAt(makeList(ITEMS), 10);
            takeOver(list.container.children.find(r => r.dataset.itemId === 'album/12'));
            renderedAt(list, 10);
            assert.deepEqual(list.built, ['album/12']);
        });
    }

    it('keeps nothing when ids repeat, rather than lose a row', () => {
        const items = ITEMS.map(i => ({ ...i }));
        items[11].id = items[10].id;
        const list = renderedAt(makeList(items), 10);
        renderedAt(list, 10);
        assert.equal(list.built.length, 9);
        assert.equal(list.container.children.length, 9);
    });

    it('matches numeric ids, which dataset stores as strings', () => {
        const items = ITEMS.map((i, n) => ({ ...i, id: n }));
        const list = renderedAt(makeList(items), 10);
        renderedAt(list, 11);
        assert.deepEqual(list.built, [15]);
    });
});
