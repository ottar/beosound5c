# Slik skal BeoSound 5c oppføre seg

Dette er en *intensjonsbeskrivelse*, ikke en beskrivelse av koden: hva
apparatet skal gjøre, og hvorfor det er valgt slik. Der koden ikke gjør
dette ennå, er det koden som er feil.

Skrevet ned 19.–20. august 2026, etter en runde med feilsøking av
høyttalerstyring, radio og lys. Punktene som står som «åpne valg» er ikke
avgjort ennå.

Oppdatert 13. september 2026: Beotone har overtatt som kilde (Music
Assistant ligger nå *bak* Beotone), og det som er avgjort siden er samlet
i «Avgjort siden» nederst. Selve holdningene over er uendret — bare navnet
på kilden er byttet der den er nevnt.

---

## Grunnholdning

**Høyttaleren er fasit.** Den vet hvor høyt den spiller, hvilken kilde den
står på og hvilken radiostasjon den sist spilte. Alt vi kan lese av den
skal vi lese av den, ikke huske selv — vår hukommelse taper hver gang en
tjeneste restartes, høyttalerens gjør det ikke.

**Et bevisst valg slår en utledning.** Der brukeren har trykket på noe,
skal det vinne over det systemet ville gjettet seg fram til. Utledning er
for tilfellene der ingen har valgt noe.

**Kilden er musikkilden, ikke systemet.** Beotone eier sitt bibliotek og
sin kø — og Music Assistant, som nå ligger bak Beotone, eier sitt. Ingen
av dem eier høyttalerne.

---

## Høyttalerstyring

### Volum går alltid rett på høyttaleren

Volum er en egenskap ved høyttaleren, ikke ved det som streamer til den.
Hjulet skal derfor alltid gå på NetworkLink via pybeoplay, uansett hvilken
kilde som spiller — også når Beotone er kilden.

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
| Beotone spiller | Beotone (:8784) |

Unntaket er målt, ikke antatt. Et hopp over NetworkLink *virker* — testet
19.08.2026: `async_forward()` → høyttaleren avslutter strømmen → MAs egen
provider oppdager det og rykker køen. Men det tok **5,4 sekunder** fra
kommando til nytt spor, mot ~0,2 sekunder når ‹ › går rett til kilden, som
eier køen. Derfor beholder kilden sin egen transport.

Målingen ble gjort mot Music Assistant. Begrunnelsen er den samme for
Beotone — den eier også sin egen kø — men den er ikke målt på nytt.

Sideeffekten av at returveien finnes er verdt å ha med: hopper noen på
selve høyttaleren eller med Beo-fjernkontrollen, henger MA seg på av seg
selv.

### Ingen skal kunne erklære en annens avspilling for «overtatt»

Flere spillere ser de samme høyttalerne — Stage er både en beoplay-høyttaler
og en spiller for kilden. Bare spilleren som faktisk driver den aktive kilden kan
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

## Avgjort siden (13.09.2026)

Alt dette fulgte av samme feil: noe ble husket som skulle vært lest av
høyttaleren — altså «høyttaleren er fasit», brutt fire steder.

**Strøm følger rommet, som volum.** Standby gikk til en IP i config, og
var feil i det øyeblikket du hørte på et annet rom. Den går nå til rommet
hjulet driver.

**Ingenting tar strømmen fra en høyttaler som er i bruk.** En Stage som
spiller TV melder seg selv som stoppet — det er nettopp det
`ignore_sources` er til for, og det er meningen at en film ikke skal holde
*vår* skjerm tent. Men auto-standby leste det som «ingenting spiller» og
sendte både stopp og standby til høyttaleren. Å slukke vår egen skjerm er
den tiltenkte halvdelen; å kommandere høyttaleren er det ikke. Spørsmålet
stilles til høyttaleren, ikke til vår hukommelse, for den kan være tom.
Strøm holder igjen når høyttaleren ikke kan spørres; stopp går likevel, så
et nettverksblaff ikke setter AV-knappen ut av spill.

**Stasjonen slippes når høyttaleren bytter kilde.** Stasjonen vi startet
ble husket for alltid, så alt som siden spilte på den høyttaleren ble
kledd som radio: AirPlay viste artisten på tittellinja, med den gamle
stasjonens tekst og logo under. En kilde vi faktisk kan lese, som ikke er
radio, rydder den bort. Tom kilde betyr «høyttaleren har ikke sagt noe
ennå», ikke «byttet».

**«Ny avspilling lander i valgt rom» håndheves nå.** Beotone ble pekt mot
en fast IP én gang ved oppstart, så den spilte alltid der uansett hva
GO-menyen sa. Rommet slås opp per avspilling, via serienummeret begge
systemene kjenner høyttaleren under. Bare for avspilling som *starter* —
å legge i kø flytter ikke musikk.

**Et valg er noe du har gjort.** Uten lagret valg ble standardhøyttaleren
skrevet inn som om den var valgt, og siden et valg slår all utledning kom
systemet aldri til å følge rommet som faktisk spilte. Ingenting lagret
betyr nå ingenting valgt.

---

## Åpne valg

Ting som er identifisert, men ikke avgjort:

1. **To fortellere om samme høyttaler.** Mindre akutt nå: MA er koblet fra
   og stempler ingenting, og beoplays egen variant er rettet (den slapp
   ikke stasjonen ved kildebytte, og meldte derfor aldri fra om at noen
   andre hadde tatt høyttaleren). Men det ligger i formen: enhver spiller
   som ser en høyttaler den ikke selv driver, kan beskrive lyden. Ryddig
   løsning er fortsatt at en spiller ikke stempler medier for en spiller
   den ikke selv har startet.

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
