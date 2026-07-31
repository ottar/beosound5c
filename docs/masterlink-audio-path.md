# MasterLink: lydvei og kildeeksponering

Hvordan musikk fra en lokal kilde (USB/lokal fil/Music Assistant/Spotify …)
havner på MasterLink-bussen, og hvordan vi velger hvilke kilder som eksponeres.
Oppsummering av koden i `services/masterlink.py` og `services/lib/masterlink_*.py`.

## Grunnprinsipp: lyd og kontroll går hver sin vei

`beo-masterlink` sender **kun kontroll-telegrammer** til en B&O **PC2** (BeoPort,
USB `0x0cd4:0x0101`, `masterlink.py:207-214`). PCM-lyden strømmes *ikke* som
bytes over USB.

Selve lyden ligger allerede inne i PC2-en: Pi-en spiller den ut via PipeWire
(`beo_tone_sink`, `masterlink.py:1172-1173`) inn på PC2-ens lydinngang. Det
`beo-masterlink` gjør er å be PC2-ens interne mikser om å **koble** den lyden
videre — enten til lokale PowerLink-høyttalere, eller ut på MasterLink-bussen.

«Sende musikk til MasterLink» = to ting samtidig:

1. **Rute lyden** på bussen (mikser-kommando til PC2).
2. **Annonsere kilden** med ML-telegrammer, så link-rom faktisk tuner inn.

## Rutingen (det som faktisk «sender» lyden)

Hjertet er `set_routing()` (`masterlink.py:1041-1063`):

```python
def set_routing(self, local=False, distribute=False, from_ml=False):
    ...
    self.send_message([0xe7, muted_byte])                            # lokal mute av/på
    self.send_message([0xe5, locally, dist_byte, 0x00, muted_byte])  # ruting
```

- `local=True` → PC2 kobler lyd til PowerLink-utgangen (lokale høyttalere).
- `distribute=True` → `dist_byte=0x01` slår på **MasterLink-distribusjonen** —
  lyden legges ut på ML-bussen.

`audio_on()` (`masterlink.py:1080-1103`) er oppstartssekvensen:
`activate_source()` (`0xE4 0x01`) → `set_routing()` → `speaker_power()` → volum.
Den spør *rollen* om den også vil distribuere til ML (`masterlink.py:1095-1097`):

```python
wants = getattr(self._role, 'wants_distribute', None)
distribute = bool(wants and wants())
self.set_routing(local=True, distribute=distribute)
```

## Tre roller — bare én er aktiv (config `masterlink.role`)

Valget skjer i `PC2Device.__init__` (`masterlink.py:281-289`):

| Rolle        | Node   | Betydning                                                                 | Handler                        |
|--------------|--------|---------------------------------------------------------------------------|--------------------------------|
| `master`     | `0xC1` | BS5c *er* ML-master. Distribuerer når et link-apparat er sett nylig.       | `lib/masterlink_master.py`     |
| `provider`   | `0xC2` | BS5c er **N.MUSIC-kildesenter** for en ekstern master (BC2/BS9000).        | `lib/masterlink_provider.py`   |
| `link`       | `0xC2` | BS5c er link-høyttaler; en annen enhet er master. Mottar lyd/metadata.     | `lib/masterlink_link.py`       |

- **master**: `wants_distribute()` sier ja så snart et link-apparat er sett innen
  `LINK_PRESENCE_WINDOW=300s` (`masterlink_master.py:74-78`). Håndterer innkommende
  `GOTO_SOURCE` fra link-rom.
- **provider**: `_assert_nmusic_source()` (`masterlink_provider.py:215-277`) skyter
  ut hele kildeburst-sekvensen — lokal init (`0xE7`/`0xE3`/`0xE5`), så
  `DISTRIBUTION_REQUEST`, `DISPLAY_SOURCE ("N MUSIC")`, `STATUS_INFO`,
  `TRACK_INFO_LONG` — som «låser» masteren på strømmen vår.

## Metadata (tittel/artist)

Provider-rollen lytter på routerens WS-strøm (`ROUTER_WS_URL`,
`masterlink_provider.py:38`) og maler om tittelen til BC2-ens 17-tegns display via
`_send_live_update` / `_send_extended_info` (`format_bc2_title`,
`masterlink_provider.py:53-74`).

## Hvordan kilder velges/eksponeres

To helt separate mekanismer, avhengig av rolle:

### Provider-rollen: du konfigurerer hvilken kilde slottet spiller

`config.json` under `masterlink.provider` (mal i `config/default.json`):

```json
"provider": { "nmusic_source": "", "nradio_source": "" }
```

Verdien er en **menynøkkel** (f.eks. `"SPOTIFY"`, `"CD"`). Når masteren ber om
kilden, kjører `_activate_configured_source()` (`masterlink_provider.py:602-647`):

1. Leser `masterlink.provider.nmusic_source` → f.eks. `"SPOTIFY"`.
2. Slår opp i `menu`-mappen → source-id `"spotify"`.
3. Poster den som `action` til `beo-router`, som starter riktig kildetjeneste.

Tomt slott = bare protokoll-assert (masteren ser oss, men ingen lokal lyd starter).

### Master-rollen: link-rommet velger, vi mapper id → kilde

Link-apparat trykker kildeknapp → sender `GOTO_SOURCE` med en **kilde-id-byte**.
`_handle_goto_source()` (`masterlink_master.py:347-378`) slår opp i
`ML_SOURCE_TO_ACTION` (`masterlink_master.py:50-65`) og videresender action-navnet
til `beo-router`. Umappede id-er får protokollsvar (så linken ikke henger), men
ingen kilde startes.

## Kan vi definere flere kilder enn N.MUSIC og N.RADIO?

Tre nivåer:

1. **Antall *lokale* kilder er allerede ubegrenset.** N.MUSIC-slottet bryr seg
   ikke om hva som spiller — Spotify/USB/MA funneler alle inn, én om gangen.
   Masteren ser bare «N MUSIC» + tittel. Forskjellen mellom de to slottene er
   *formen på metadata-strukturen*, ikke spilleren
   (`docs/plan-masterlink-roles.md:16`).

2. **N.MUSIC/N.RADIO er de to «N.\*» (Network)-kildene** B&O definerer for et
   PC-basert kildesenter. BS5c presenterer seg som én `SOURCE_CENTER`-node
   (`0xC2`). Andre kilde-id-er i ML-kartet (CD `0x8D`, RADIO `0x6F`, A.MEM
   `0x79`, A.AUX `0x97` …, `masterlink_master.py:68-72`) tilhører *fysiske*
   B&O-apparater, ikke et PC-kildesenter.

3. **Den harde grensen: hver kilde er en reverse-engineered burst.** For å låse
   en master sender vi en byte-sekvens fanget fra ekte maskinvare
   (`_assert_nmusic_source`, `masterlink_provider.py:215-277`) — STATUS_INFO og
   TRACK_INFO_LONG har *kildespesifikk* form (kildebyte bakt inn overalt).
   - **N.MUSIC (`0x7A`)** — BC2-verifisert 04/2026.
   - **N.RADIO (`0xA1`)** — *uverifisert*, bygget ved å bytte `0x7A → 0xA1` og
     regne om checksums (`masterlink_provider.py:283-288`).

   Et tredje kildeslag ville trenge egen pakkefangst mot ekte maskinvare for å
   finne riktig burst-form — samme åpne jobb som gjenstår for N.RADIO
   (`plan-masterlink-roles.md:32`).

### Hva kan vi gjøre?

- **Mate hvilken som helst lokal MA-kilde inn i N.MUSIC:** ja, i dag, via config.
- **Regelbasert fordeling** (radio-formet metadata → N.RADIO, ellers N.MUSIC) i
  stedet for én fast kilde per slott: mulig uten protokollarbeid — åpent
  designspørsmål (`plan-masterlink-roles.md:62`).
- **Et helt nytt ML-kildeslag:** nei, ikke uten (a) å velge en kilde-id
  måls-masteren faktisk har knapp for, og (b) fange + verifisere en ny
  assert-burst mot ekte utstyr.

> Provider-rollen (BS5c som kilde *for* en ekstern B&O-master) er litt på siden av
> MA-UI-fokuset, men koden finnes og er reell.

## Relaterte filer

- `services/masterlink.py` — PC2Device, mikser/ruting, decode-tabeller, HTTP-API.
- `services/lib/masterlink_master.py` — master-rolle (GOTO_SOURCE, klokke, distribute).
- `services/lib/masterlink_provider.py` — provider-rolle (N.MUSIC/N.RADIO burst, metadata).
- `services/lib/masterlink_link.py` — link-rolle (mottak/dekoding).
- `docs/plan-masterlink-roles.md` — rolleplan, verifiseringsstatus, åpne punkter.
