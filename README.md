# delimgb

Orodje ukazne vrstice za storitev Delim GB v Mojem Telekomu. Preveri, koliko prejetih GB ima številka še na voljo in koliko jih ostane darovalcu. Ko stanje pade pod prag, pošlje obvestilo v Telegram in po potrebi podari nove GB.

## Zahteve

- Python 3.10 ali novejši
- Playwright s Chromiumom (namesti se v naslednjem koraku)
- račun Moj Telekom, ki upravlja darovalca in prejemnika

Bot v Telegramu ni obvezen; brez njega se obvestila izpisujejo samo v terminal. Orodje deluje v Linuxu in Windows. Ukazi spodaj so za Linux; v Windows je namesto `venv/bin/` pot `venv\Scripts\`.

## Namestitev

```bash
python3 -m venv venv
venv/bin/pip install -r requirements.txt
venv/bin/playwright install --with-deps chromium
cp .env.example .env && chmod 600 .env   # vpišite svoje vrednosti
venv/bin/python delimgb.py login          # enkratna prijava z 2FA
```

Brez zaslona (npr. prek SSH) `login` teče brez okna in v terminalu zahteva e-pošto, geslo in kodo 2FA. Če 2FA zahteva potrditev v aplikaciji Moj Telekom, počaka do 5 minut. Trenutni korak shrani v `login.png`.

Z zaslonom (tudi v Windows) se odpre okno brskalnika za običajno prijavo. Način lahko izsilite z `--window` ali `--cli`. Prijavo lahko opravite tudi na drugem računalniku in nato `session.json` kopirate na strežnik.

> `session.json` je veljavna prijava v vaš račun. Datoteka ima pravice 600. Ne pošiljajte je in je ne objavljajte.

## Uporaba

```
python delimgb.py status 041000000               # izpiše stanje, nikoli ne podarja
python delimgb.py check 041000000                # samo obvestilo
python delimgb.py check 041000000 --topup 10     # pod pragom podari 10 GB
python delimgb.py share 041000000 50             # takoj podari 50 GB
```

`check` in `status` sprejmeta več številk hkrati. Darovalec je `DONOR` iz `.env` ali `--from 070000000`.

### Samodejno preverjanje

V Linuxu vnos dodate z ukazom `crontab -e`. Pot `/opt/delimgb` zamenjajte z mapo, v kateri je orodje. Cron naj teče pod uporabnikom, ki je lastnik `session.json` in `state.json`.

```
*/10 * * * * cd /opt/delimgb && venv/bin/python delimgb.py check 041000000 --topup 10 >> check.log 2>&1
```

V Windows uporabite Razporejevalnik opravil, na primer z ukazom v PowerShellu:

```powershell
schtasks /Create /TN delimgb /SC MINUTE /MO 10 /TR "C:\delimgb\venv\Scripts\pythonw.exe C:\delimgb\delimgb.py check 041000000 --topup 10"
```

Pot `C:\delimgb` zamenjajte z mapo, v kateri je orodje. `pythonw.exe` teče brez okna konzole. Opravilo se izvaja, ko ste prijavljeni v Windows. Izbrišete ga z ukazom `schtasks /Delete /TN delimgb`.

Zagon na 10 minut hkrati preprečuje, da seja poteče zaradi neaktivnosti.

## Nastavitve

V `.env` so nastavitve za celotno orodje. Številko, ki jo preverite, in količino podarjenih GB določite pri ukazu.

| Spremenljivka | Privzeto | Zastavica | Opis |
|---|---|---|---|
| `TELEGRAM_BOT_TOKEN` | – | – | žeton bota od @BotFather (neobvezno) |
| `TELEGRAM_CHAT_ID` | – | – | ID klepeta od @userinfobot (neobvezno) |
| `DONOR` | – | `--from` | številka, ki podarja GB |
| `THRESHOLD_GB` | 5 | `--below` | prag za obvestilo ali podarjanje |
| `SHARE_MAX_GB_MONTH` | 100 | `--cap` | največ podarjenih GB na številko na mesec |
| `FAIL_ALERT_AFTER` | 3 | – | obvestilo po toliko napakah zapored |
| `ALERT_REPEAT_HOURS` | 6 | – | ponovitev obvestila, dokler napaka traja |
| `SESSION_WARN_DAYS` | 2 | – | opozorilo toliko dni pred iztekom prijave |

## Delovanje

### Obvestila in podarjanje

- Brez zastavice `--topup` ukaz `check` nikoli ne podarja. Pod pragom pošlje eno sporočilo, naslednje šele, ko stanje enkrat preseže prag in znova pade.
- Z `--topup 10` namesto tega podari 10 GB. Dovoljene količine so 5, 10, 20 in 50 GB.
- Posamezna številka dobi največ `--cap` GB na mesec. Ko je meja dosežena, pride eno sporočilo, do konca meseca pa ni več podarjanja.
- Naslednji zagon preveri, ali so podarjeni GB res prispeli. Če niso, se to šteje za napako.
- Tudi `share` se šteje v mesečno mejo. Za prekoračitev dodajte `--force`.
- Pred podarjanjem se preveri, ali ima darovalec dovolj GB.
- Napaka je vsak zagon, ki ne prebere stanja, tudi zaradi potekle prijave. Po `FAIL_ALERT_AFTER` zaporednih napakah se pošlje obvestilo, ki se ponavlja vsakih `ALERT_REPEAT_HOURS` ur, dokler napaka traja.
- `SESSION_WARN_DAYS` dni pred iztekom prijave se pošlje eno opozorilo.

### Prijava in seja

Skripta se nikoli ne prijavi sama. Uporablja sejo, ki jo shrani `login`:

1. Vsak zagon odpre strani brez okna s shranjeno sejo in shrani osvežene piškotke.
2. Ko seja na spletni strani poteče, jo brskalnik obnovi prek Telekomove tihe prijave SSO brez 2FA, dokler je prijava na prijava.telekom.si še veljavna.
3. Ko poteče tudi ta prijava, preverjanje ne uspe, obvestilo o napaki pa vsebuje prošnjo za ponovno prijavo in čas zadnjega uspešnega preverjanja.

Hkrati teče le en zagon. Ostali čakajo na `delimgb.lock`, zato cron in ročni `share` ne prepišeta `session.json` ali `state.json`. Sistem zaklep sprosti tudi, če se zagon sesuje.

### Prvi dan v mesecu

Prejeti GB potečejo ob koncu meseca. Prvi dan v mesecu se zaloga darovalca ponastavi na 500 GB, prejemnik pa okoli 00.05 samodejno znova prejme 50 GB. Zagoni med 00.00 in 00.20 (po ljubljanskem času) se zato preskočijo.

## Tehnične podrobnosti

### Branje stanja

| Stran | URL | Prebrano besedilo |
|---|---|---|
| Poraba prejemnika | `/sl/MobileDashboard/MobileReadonly/PrepaidUsage/<številka>` | `Prejeti GB v SLO 12 GB Poteče: 30. 11. 2026` |
| Zaloga darovalca | `/sl/MobileDashboard/MobileReadonly/DataShare/<darovalec>` | `Na voljo še 91 GB od 500 GB` |

### Podarjanje GB

Postopek ima tri strani pod številko darovalca, vse zahtevajo shranjeno sejo:

1. `GET /sl/Applications/DataSharing/Index/<darovalec>`: obrazec se pošlje na `.../Confirm/<darovalec>`.
   - Prejemnik: spustni seznam po meri (`.dropdown.searchable`), pravo polje `ReceiverMsisdn` je skrito. Skripta izbere element `ul.dd-options li` s številko; njegov `onclick` izpolni `ReceiverMsisdn` in `ReceiverMsisdnFriendlyName`. GB lahko prejmejo le številke s tega seznama.
   - Količina: potrditveno polje za vsako možnost, ki se označi s klikom na `#check-<ServiceId>`.

     | Količina | Polje | ServiceId |
     |---|---|---|
     | 5 GB | `DataSharingOptions[0]` | 2258 |
     | 10 GB | `DataSharingOptions[1]` | 2259 |
     | 20 GB | `DataSharingOptions[2]` | 2260 |
     | 50 GB | `DataSharingOptions[3]` | 2597 |

     Vse možnosti so brezplačne. Skripta ServiceId ne vsebuje v kodi, temveč ga poišče prek skritega polja `OptionName` (npr. `Delim 10 GB`).
   - Skripta označi `agree` in pošlje obrazec (NAPREJ).
2. Potrditev (`02 / 03`) prikaže količino, prejemnika, `Veljavnost 30. 11. 2026 (23:59:59)` in `0 €`. Obrazec se pošlje na `.../Finalize/<darovalec>` s skritimi polji `Option.*`, `ReceiverMsisdn`, `x_csrf_mt_field` in potrditvenim poljem `agreeCB`. Skripta pred potrditvijo preveri, da so na strani pravilna količina, prejemnik in `0 €`. Nato označi `agreeCB` in pošlje (POTRDI).
3. Rezultat (`03 / 03 ZAKLJUČENO`) prikaže podarjene GB. Prejemnik dobi SMS.

Zaloga darovalca se takoj zmanjša (90,9 → 85,9 GB), prejemnikovi `Prejeti GB v SLO` pa se povečajo.

V Chromiumu brez okna lepljiva glava prekrije spustni seznam in potrditvena polja. Zato skripta uporablja visoko okno (1280 × 2000) in klike sproži prek JS (`dispatch_event("click")` / `el.click()`).
