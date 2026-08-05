/**
 * Tests for the MUSIC view's row mapping — the contract between
 * web/softarc/music_assistant.html and the ArcList in script-v2.js.
 *
 * ── Row ids ──
 *
 * The ArcList reconciles rows by id between frames (script-v2.js render()):
 * a row whose id it saw last frame is reused and moved, anything it did not
 * see is swept. Two rows sharing an id break that — the second one cannot be
 * matched, so a replacement is minted every frame while the stranded node
 * keeps the position it was born at. On screen: a Discover section header
 * smeared down the list, one copy per frame scrolled.
 *
 * Music Assistant produces exactly that on its own — `music/recommendations`
 * returns an Apple Music "Recently Played" folder and a library "Recently
 * played" one, both with item_id `recently_played` — so the fixture below is
 * the real captured Discover level, collision included.
 *
 * Loads mapMaItem out of the inline <script> in web/softarc/music_assistant.html
 * the same way test_lights_math.js slices web/sources/lights/view.js.
 *
 * Run with: node --test tests/unit/js/test_ma_row_ids.js
 */

const { describe, it } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const REPO = path.resolve(__dirname, '../../..');

function loadMapMaItem() {
    const html = fs.readFileSync(
        path.join(REPO, 'web/softarc/music_assistant.html'), 'utf8');
    const start = html.indexOf('function mapMaItem');
    assert.notEqual(start, -1, 'mapMaItem not found in music_assistant.html');

    // Balance braces from the function header to its closing brace.
    let depth = 0, i = html.indexOf('{', start), end = -1;
    for (; i < html.length; i++) {
        if (html[i] === '{') depth++;
        else if (html[i] === '}' && --depth === 0) { end = i + 1; break; }
    }
    assert.notEqual(end, -1, 'mapMaItem is unbalanced');

    const ctx = vm.createContext({});
    vm.runInContext(html.slice(start, end) + '\nmapMaItem;', ctx);
    return vm.runInContext('mapMaItem', ctx);
}

const mapMaItem = loadMapMaItem();

const browse = JSON.parse(fs.readFileSync(
    path.join(REPO, 'web/json/demo/music_assistant_browse.json'), 'utf8'));
const discover = browse.discover;
const artists = browse.artists;

describe('MA Discover fixture', () => {
    it('still carries the duplicate header id this guards against', () => {
        const headerIds = discover.items
            .filter(i => i.type === 'header').map(i => i.id);
        assert.notEqual(new Set(headerIds).size, headerIds.length,
            'fixture no longer reproduces the collision — recapture kept a ' +
            'deduplicated Discover, so this test proves nothing');
    });
});

describe('mapMaItem', () => {
    it('gives every row in a level a unique id', () => {
        const ids = discover.items.map(mapMaItem).map(r => r.id);
        const seen = new Set();
        const dupes = ids.filter(id => seen.size === seen.add(id).size);
        assert.deepEqual(dupes, [], `duplicate row ids: ${dupes.join(', ')}`);
    });

    it('keeps a row id stable across renders of the same level', () => {
        const first = discover.items.map(mapMaItem).map(r => r.id);
        const second = discover.items.map(mapMaItem).map(r => r.id);
        assert.deepEqual(second, first,
            'ids must be a pure function of the level — the ArcList reuses ' +
            'a row only when its id survives from the previous frame');
    });

    it('marks header rows as non-actionable', () => {
        const header = discover.items.map(mapMaItem)
            .find(r => r._maType === 'header');
        assert.ok(header, 'no header row in the fixture');
        assert.equal(header.header, true);
        assert.equal(header.actionable, false);
    });
});

describe('artist rows', () => {
    // The arc list only draws a thumbnail on a .arc-cover row and only rounds
    // it on .arc-avatar, so both flags have to come from the mapper — the
    // service still sends artists with cover:false.
    it('opt into a round thumbnail even though the service says cover:false', () => {
        assert.equal(artists.items[0].cover, false, 'fixture no longer has cover:false');
        for (const row of artists.items.map(mapMaItem)) {
            assert.equal(row.cover, true, `${row.name} has no thumbnail`);
            assert.equal(row.avatar, true, `${row.name} is not round`);
        }
    });

    it('show the photo when there is one', () => {
        const withPhoto = artists.items
            .map((it, i) => [it, mapMaItem(it, i)])
            .filter(([raw]) => raw.image);
        assert.ok(withPhoto.length, 'fixture has no artist photos');
        for (const [raw, row] of withPhoto) {
            assert.equal(row.image, raw.image);
            // createImageElement checks `icon` before `image` — an icon left
            // on the row would silently win and the photo would never render.
            assert.equal(row.icon, undefined, `${row.name} kept an icon`);
        }
    });

    it('fall back to a mic icon, not the generic folder', () => {
        const withoutPhoto = artists.items
            .filter(it => !it.image).map((it, i) => mapMaItem(it, i));
        assert.ok(withoutPhoto.length, 'fixture has no artists missing a photo');
        for (const row of withoutPhoto) {
            assert.equal(row.icon, 'microphone-stage', `${row.name} shows ${row.icon}`);
        }
    });

    it('are round in Discover too, where they sit between albums and tracks', () => {
        const discoverArtists = discover.items
            .filter(it => it.media_type === 'artist').map((it, i) => mapMaItem(it, i));
        assert.ok(discoverArtists.length, 'fixture has no Discover artist rows');
        for (const row of discoverArtists) assert.equal(row.avatar, true);
    });

    it('leave album and track rows square', () => {
        const others = discover.items
            .filter(it => it.type !== 'header' && it.media_type !== 'artist')
            .map((it, i) => mapMaItem(it, i));
        assert.ok(others.length);
        for (const row of others) assert.notEqual(row.avatar, true, `${row.name} went round`);
    });
});

describe('ArcList row sweep', () => {
    it('removes stranded rows by walking the DOM, not the id map', () => {
        // The Map is keyed by itemId, so a shadowed duplicate is invisible to
        // it; sweeping the Map alone leaves that node in the list forever.
        const src = fs.readFileSync(
            path.join(REPO, 'web/softarc/script-v2.js'), 'utf8');
        const sweepLine = src.split('\n').find(l => /!used\.has\(el\)\) el\.remove/.test(l));
        assert.ok(sweepLine, 'no row sweep found in script-v2.js');

        const sweepStart = src.lastIndexOf('\n', src.indexOf(sweepLine));
        const sweep = src.slice(sweepStart - 200, sweepStart + sweepLine.length + 1);
        assert.match(sweep, /querySelectorAll\('\.arc-item:not\(\.breadcrumb\)'\)/,
            'the sweep must iterate the container, not the reconcile Map');
        assert.doesNotMatch(sweep, /existing\.forEach/,
            'sweeping `existing` misses rows shadowed by a duplicate id');
    });
});
