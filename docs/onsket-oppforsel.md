# Slik skal BeoSound 5c oppføre seg

Dette er en *intensjonsbeskrivelse*, ikke en beskrivelse av koden: hva
apparatet skal gjøre, og hvorfor det er valgt slik. Der koden ikke gjør
dette ennå, er det koden som er feil.

Skrevet ned 19.–20. august 2026, etter en runde med feilsøking av
høyttalerstyring, radio og lys. Punktene som står som «åpne valg» er ikke
avgjort ennå.

---

## Grunnholdning

**Høyttaleren er fasit.** Den vet hvor høyt den spiller, hvilken kilde den
står på og hvilken radiostasjon den sist spilte. Alt vi kan lese av den
skal vi lese av den, ikke huske selv — vår hukommelse taper hver gang en
tjeneste restartes, høyttalerens gjør det ikke.

**Et bevisst valg slår en utledning.** Der brukeren har trykket på noe,
skal det vinne over det systemet ville gjettet seg fram til. Utledning er
for tilfellene der ingen har valgt noe.

**Music Assistant er musikkilden, ikke systemet.** MA eier sitt bibliotek
og sin kø. Den eier ikke høyttalerne.

---

## Høyttalerstyring

### Volum går alltid rett på høyttaleren

Volum er en egenskap ved høyttaleren, ikke ved det som streamer til den.
Hjulet skal derfor alltid gå på NetworkLink via pybeoplay, uansett hvilken
kilde som spiller — også når Music Assistant er kilden.

Å be en streaming-backend om å videreformidle en kommando om maskinvare
den ikke eier, virker helt til den ikke gjør det: det fungerte for MAs egen
avspilling og gjorde stille ingenting for høyttalerens egen radio.

### Valgt rom beholder kontrollen

Rommet du velger i GO-menyen eier hjulet, skjermen og kommandoene **til du
velger et annet rom**. Ikke i 60 sekunder, ikke til noe annet begynner å
bråke — til du velger om.

Utledningen (hvem som spiller, hvem som er master i en gruppe, hvem du sist
rørte) gjelder bare når ingenting er valgt.

Valget skal overleve omstart.

### Ny avspilling lander i valgt rom

Starter du noe, skal det starte der du har valgt — også hvis et annet rom
allerede spiller. En vekkerklokke på kjøkkenet skal ikke kunne kapre en
stasjon du starter til stua.

### Gruppevolum skalerer, det utjevner ikke

Å joine på B&O deler en *kilde*, ikke et volum: hvert rom har sitt eget
nivå. Når rommene er joinet, skal hjulet flytte hele gruppa
**forholdsmessig** — et kjøkken du bevisst har skrudd ned skal forbli
nedskrudd i forhold til stua.

Hver høyttaler har sitt eget tak (Stage 0.50, CA17 0.40), så alle får en
brøkdel av *sitt* område, aldri et delt tall.

Dette gjelder gruppa slik høyttalerne rapporterer den — en gruppe laget i
Beo-appen, av Music Assistant eller fra høyttalerens egne knapper leses
likt.

### Transport

Transport skal styre høyttaleren direkte, med **ett bevisst unntak**:

| Situasjon | Går til |
| --- | --- |
| B&O-radio spiller | Høyttaleren (:8785) |
| Ingen av våre kilder er aktive — vekkerklokke, Beo-appen, DLNA-push | Høyttaleren (:8785) |
| Music Assistant spiller | MA (:8766) |

Unntaket er målt, ikke antatt. Et hopp over NetworkLink *virker* — testet
19.08.2026: `async_forward()` → høyttaleren avslutter strømmen → MAs egen
provider oppdager det og rykker køen. Men det tok **5,4 sekunder** fra
kommando til nytt spor, mot ~0,2 sekunder når ‹ › går rett til MA, som
eier køen. Derfor beholder MA sin egen transport.

Sideeffekten av at returveien finnes er verdt å ha med: hopper noen på
selve høyttaleren eller med Beo-fjernkontrollen, henger MA seg på av seg
selv.

### Ingen skal kunne erklære en annens avspilling for «overtatt»

Flere spillere ser de samme høyttalerne — Stage er både en beoplay-høyttaler
og en MA-spiller. Bare spilleren som faktisk driver den aktive kilden kan
melde at kilden er overtatt utenfra. En tilskuer som ser høyttaleren lyse
opp, skal ikke få lov til å rive vekk kilden vi selv startet to sekunder
tidligere.

En spiller som nettopp har startet, har ingen historikk å kalle noe
«eksternt» ut fra, og skal tie en stund.

---

## Radio

**RADIO er høyttalerens egen kilde**, ikke bibliotekmedier. Den browses som
én flat favorittliste lest av høyttaleren, og GO spiller.

**Kildeknappen velger kilden, ikke en stasjon.** RADIO (og N.RADIO) på en
Beolink 1000 skal aktivere BEO RADIO på høyttaleren *uten* å oppgi stasjon
— da gjenopptar høyttaleren den den sist spilte. Vi skal ikke lagre «siste
stasjon»; den som spilte den husker den allerede, og husker den også etter
at vi har restartet.

**Kilden følger høyttaleren.** Stopper eller pauses radioen utenfra — Beo-
appen, høyttalerens egne knapper, et annet rom som låner opplevelsen —
skal kilden gi seg selv fra seg i stedet for å bli hengende som «spiller».
Den skal aldri starte avspilling av seg selv; den skal bare kunne slippe.

**En kilde kan eie flere fjernkontrollknapper.** B&O-radio svarer på både
RADIO og N.RADIO.

---

## Knapper og ruting

**BeoSound-ens egne knapper er alltid lokale.** Audio/video-flaggene
avgjør hvilke *fjernkontroll*-enhetstyper boksen svarer for, og skal aldri
kunne stoppe frontpanelets egen GO eller ‹ ›.

**Kilden avgjør hvor transporten går**, ikke en global innstilling:
`player.type` betyr «standard-/hvilespiller», ikke «den eneste spilleren».
MUSIC og RADIO skal kunne stå side om side og være valgbare uten omstart,
med bare én som spiller av gangen.

---

## LYS (Home Assistant)

En rad er **navn over en bar**, og ingenting annet. Ingen prosent, ingen
kelvin, ingen pære.

- **Baren står på alle rader**, ikke bare den valgte, så lista leses som en
  kolonne med målere. Et slukket lys er et tomt spor, ikke en tom rad.
- **240 px fast bredde.** Radene beskjæres mot hjulets rim, og trimmen er
  størst på midtraden — en bar som fylte raden ville vært kortest der du
  ser på den, og da kan ikke nivåene sammenlignes nedover lista.
- **Volumhjulet er kontinuerlig.** Lampen skal følge hjulet mens du vrir,
  ikke hoppe når du slipper.
- **En halv omdreining tar 0 → 100 %.** En lampe er ikke verdt mer hjul enn
  det. (Mastervolumet beholder sin egen kurve.)
- **Et slukket lys dimmes opp fra 0**, ikke fra sitt gamle nivå: den tomme
  baren du ser på *er* utgangspunktet.
- **GO tenner på HAs eget nivå** — det er den ene veien tilbake til «som
  det var».

---

## Åpne valg

Ting som er identifisert, men ikke avgjort:

1. **To fortellere om samme høyttaler.** MA stempler medieoppdateringer for
   høyttalere den ikke spiller på, og konkurrerer med beoplay om hvem som
   sist beskrev lyden. Volum og transport er nå immune (de går på
   høyttaleren uansett), men PLAYING-visningen kan fortsatt vise feil
   avsender. Ryddig løsning: MA-spilleren stempler ikke medier for en
   spiller den ikke selv har startet.

2. **Alt av transport via pybeoplay likevel?** Prisen er de 5,4 sekundene
   over. Avvist for nå.

3. **«ALLE LYS»-rad** øverst i LYS-menyen (GO = slukk alt / tenn alt).
   Ottar tar den selv ved behov.

4. **Fargetemperatur (‹ ›) i LYS** virker, men har ingen synlig
   tilbakemelding etter at kelvin ble fjernet fra raden — og ingen av de
   labelede HA-lampene støtter `color_temp` i dag.

5. **Video-hendelser fra en BeoRemote** går nå til Home Assistant, siden
   ingen kilde er mappet til en videoknapp. Sett `remote.handle_all: true`
   hvis noe var avhengig av det motsatte.
