#!/usr/bin/env python3
"""
Fonti dei prezzi: Borsa Italiana (in tempo reale, per gli avvisi) e Yahoo Finance
(solo per riempire i buchi dello storico, mai al momento di un avviso).
"""

import requests
import re
import pandas as pd
from typing import Any, Dict, Optional, Tuple
from datetime import datetime
import time
from .profiler import profile

# Un titolo senza scheda su Borsa Italiana (ISIN sbagliato o non quotato a Milano) si
# riprova dopo questi secondi, invece che a ogni giro: meno richieste e meno righe nel log
RIPROVA_SENZA_SCHEDA = 600
# Tempi massimi verso Borsa Italiana, (connessione, lettura) in secondi: una risposta
# normale arriva in meno di un secondo, chi tace più a lungo non risponde più
TIMEOUT_BORSA = (2, 3)
# Il prezzo è in <span class="... -formatPrice"><strong>20,31</strong>; prima
# dell'apertura il <strong> è vuoto
PREZZO = re.compile(r'-formatPrice[^>]*>\s*<strong[^>]*>([^<]+)</strong>', re.IGNORECASE)
PREZZO_VUOTO = re.compile(r'-formatPrice[^>]*>\s*<strong[^>]*>\s*</strong>', re.IGNORECASE)


class BorsaItalianaProvider:
    """Prezzo in tempo reale dalla scheda del titolo su Borsa Italiana (per ISIN)."""

    def __init__(self, timeout=TIMEOUT_BORSA):
        self.timeout = timeout
        # time.monotonic() oltre il quale non si comincia un secondo tentativo (il giro è finito)
        self.scadenza = float('inf')
        # Sessione condivisa: riusa la connessione HTTPS tra un titolo e l'altro
        self.session = requests.Session()
        # La pagina finale di ogni ISIN (es. .../US4581401001-BGEM.html), per saltare il redirect
        self._url_finale: Dict[str, str] = {}
        # True dopo una risposta 429 o 403: Borsa Italiana chiede di rallentare
        self.troppe_richieste = False
        # True se l'ultima lettura non ha avuto risposta (rete giù, timeout, errore del server)
        self.non_risponde = False
        # ISIN senza scheda -> quando riprovarli (time.monotonic())
        self._senza_scheda: Dict[str, float] = {}

    def scheda(self, isin: str) -> str:
        """L'indirizzo della scheda del titolo (quello ricordato, se c'è già stata una lettura)."""
        return self._url_finale.get(isin) or f"https://www.borsaitaliana.it/borsa/azioni/scheda/{isin}.html"

    @profile()
    def get_price(self, isin: str) -> Tuple[Optional[float], Optional[str]]:
        """Prezzo e nome del titolo, oppure (None, None)."""
        price, company_name, _ = self._fetch_data_for_isin(isin)
        return price, company_name

    def _scarica(self, isin: str, url: str, headers: dict):
        """La pagina, con un solo secondo tentativo su una connessione nuova se il primo scade.

        Il secondo tentativo parte solo se finisce, nel caso peggiore, dentro il giro.
        """
        try:
            return self.session.get(url, headers=headers, timeout=self.timeout)
        except (requests.Timeout, requests.ConnectionError):
            if time.monotonic() + sum(self.timeout) > self.scadenza:
                raise
        self.session.close()   # chiude le connessioni tenute aperte: la prossima richiesta ne apre una nuova
        try:
            risposta = self.session.get(url, headers=headers, timeout=self.timeout)
        except Exception:
            print(f"🔁 Borsa Italiana, secondo tentativo con connessione nuova per {isin}: fallito")
            raise
        print(f"🔁 Borsa Italiana, secondo tentativo con connessione nuova per {isin}: riuscito")
        return risposta

    def _fetch_data_for_isin(self, isin: str) -> Tuple[Optional[float], Optional[str], Optional[datetime]]:
        """Recupera prezzo e nome azienda per un ISIN in una singola richiesta."""
        self.non_risponde = False
        if self._senza_scheda.get(isin, 0) > time.monotonic():
            return None, None, None

        # Azioni, azioni estere, ETF e BTP: ognuno ha la sua scheda (le altre rimandano
        # al listino A-Z). Dopo la prima lettura vale l'indirizzo ricordato
        markets = [
            ("italiano", f"https://www.borsaitaliana.it/borsa/azioni/scheda/{isin}.html"),
            ("globale", f"https://www.borsaitaliana.it/borsa/azioni/global-equity-market/scheda/{isin}.html"),
            ("etf", f"https://www.borsaitaliana.it/borsa/etf/scheda/{isin}.html"),
            ("btp", f"https://www.borsaitaliana.it/borsa/obbligazioni/mot/btp/scheda/{isin}.html"),
        ]
        if isin in self._url_finale:
            markets.insert(0, ("ultima pagina", self._url_finale[isin]))
        errori = []
        # True se nessuna pagina ha la scheda del titolo (404 o rimando al listino A-Z)
        definitivo = True

        headers = {
            'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36'
        }
        
        for market_type, url in markets:
            try:
                response = self._scarica(isin, url, headers)
                if response.status_code in (403, 429):
                    # 429 troppe richieste, 403 bloccati: si smette e si fa una pausa
                    self.troppe_richieste = True
                    return None, None, None
                if response.status_code == 200:
                    html_content = response.text
                    
                    # Estrai sia prezzo che nome azienda dalla stessa risposta
                    price = self._extract_price_from_html(html_content)
                    company_name = self._extract_company_name_from_html(html_content)
                    
                    if price is not None:
                        self._url_finale[isin] = response.url
                        return price, company_name, datetime.now()
                    if '/scheda/' in response.url and PREZZO_VUOTO.search(html_content):
                        # La scheda c'è ma ancora senza prezzo (prima dell'apertura, o nessun
                        # contratto oggi): niente errore e niente altre pagine
                        self._url_finale[isin] = response.url
                        return None, company_name, None
                    if '/scheda/' in response.url:
                        # La scheda c'è ma il prezzo non si legge (pagina cambiata?): le altre
                        # pagine non andrebbero meglio
                        errori.append(f"{market_type}: prezzo non trovato")
                        definitivo = False
                        break
                    else:
                        # Un ISIN sconosciuto finisce sul listino A-Z
                        errori.append(f"{market_type}: nessuna scheda")
                else:
                    errori.append(f"{market_type}: status {response.status_code}")
                    if response.status_code != 404:
                        # Errore del server: le altre pagine non andrebbero meglio
                        definitivo = False
                        self.non_risponde = True
                        break

            except Exception as e:
                # Rete giù o timeout: provare le altre pagine costerebbe altri timeout
                errori.append(f"{market_type}: {e.__class__.__name__}")
                definitivo = False
                self.non_risponde = True
                break

        if definitivo:
            # Nessuna scheda (non un problema di rete o della pagina): si riprova più tardi
            self._senza_scheda[isin] = time.monotonic() + RIPROVA_SENZA_SCHEDA
            self._url_finale.pop(isin, None)   # la pagina ricordata non c'è più
            print(f"❌ Nessun prezzo per ISIN {isin} ({'; '.join(errori)}): "
                  f"riprovo fra {RIPROVA_SENZA_SCHEDA // 60} minuti")
        else:
            print(f"❌ Nessun prezzo per ISIN {isin} ({'; '.join(errori)})")
        return None, None, None

    def _extract_price_from_html(self, html_content: str) -> Optional[float]:
        """Il prezzo della scheda (formatPrice), o None.

        Niente ripieghi su altri numeri della pagina: se Borsa Italiana cambia la pagina,
        meglio nessun prezzo (e l'errore nel log) che un prezzo sbagliato nello storico.
        """
        trovato = PREZZO.search(html_content)
        return self._parse_price_string(trovato.group(1).strip()) if trovato else None

    def _extract_company_name_from_html(self, html_content: str) -> Optional[str]:
        """Estrae il nome dell'azienda dal contenuto HTML di Borsa Italiana."""
        try:
            # Pattern principale: cerca la classe specifica t-text -flola-bold -size-xlg -inherit
            # che contiene il nome dell'azienda in un tag <a> dentro <h1>
            main_pattern = r'<h1[^>]*class="[^"]*t-text[^"]*-flola-bold[^"]*-size-xlg[^"]*-inherit[^"]*"[^>]*>\s*<a[^>]*>([^<]+)</a>\s*</h1>'
            main_match = re.search(main_pattern, html_content, re.IGNORECASE)
            
            if main_match:
                company_name = main_match.group(1).strip()
                if company_name and len(company_name) > 2:
                    return company_name
            
            # Pattern alternativo: cerca solo la classe senza il tag <a>
            alt_pattern = r'class="[^"]*t-text[^"]*-flola-bold[^"]*-size-xlg[^"]*-inherit[^"]*"[^>]*>([^<]+)<'
            alt_match = re.search(alt_pattern, html_content, re.IGNORECASE)
            
            if alt_match:
                company_name = alt_match.group(1).strip()
                if company_name and len(company_name) > 2:
                    return company_name
            
            # Fallback: pattern originale per il titolo
            title_pattern = r'<title>Azioni\s+([^:]+):\s*quotazioni'
            title_match = re.search(title_pattern, html_content, re.IGNORECASE)
            
            if title_match:
                company_name = title_match.group(1).strip()
                if company_name and len(company_name) > 2:
                    return company_name
            
            return None
            
        except Exception as e:
            print(f"❌ Errore estrazione nome azienda: {e}")
            return None

    def _parse_price_string(self, price_str: str) -> Optional[float]:
        """Converte stringa prezzo in float."""
        if not price_str:
            return None
        
        try:
            # Rimuovi tutto tranne numeri, virgole e punti
            clean_price = re.sub(r'[^\d,.]', '', str(price_str))
            
            if not clean_price:
                return None
            
            # Gestisci formato italiano (virgola come decimale)
            if ',' in clean_price and '.' not in clean_price:
                # Solo virgola - assume sempre decimale per prezzi finanziari
                clean_price = clean_price.replace(',', '.')
            elif ',' in clean_price and '.' in clean_price:
                # Formato italiano: 1.234,56
                if clean_price.rfind(',') > clean_price.rfind('.'):
                    clean_price = clean_price.replace('.', '').replace(',', '.')
                else:
                    # Formato US: 1,234.56
                    clean_price = clean_price.replace(',', '')
            
            price = float(clean_price)
            
            # Sanity check
            if 0.001 <= price <= 100000:
                return price
            
            return None
                
        except (ValueError, TypeError):
            return None


class YahooFinanceProvider:
    """Storico Yahoo (chart API) per riempire i buchi della tabella prezzi."""

    URL = "https://query2.finance.yahoo.com/v8/finance/chart"

    def __init__(self, config: Optional[Dict[str, Any]] = None):
        settings = config or {}
        self.timeout = int(settings.get("timeout", 20))
        self.max_retries = max(0, int(settings.get("max_retries", 2)))
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "ISIN-Monitor/1.0"})

    def get_series(self, symbol: str, period: str, interval: str) -> pd.DataFrame:
        """Prezzi di chiusura di ogni barra: colonne ts (UTC) e price.

        Es. period '7d' con interval '1m', '60d' con '5m', '1y' con '1d'
        (Yahoo dà il dato al minuto solo per gli ultimi 7 giorni, ai 5 minuti per 60).
        """
        params = {
            "range": period,
            "interval": interval,
            "events": "history",
            "includePrePost": "false",
            "includeAdjustedClose": "false",
        }
        last_error: Optional[Exception] = None
        for attempt in range(self.max_retries + 1):
            try:
                response = self.session.get(
                    f"{self.URL}/{symbol}", params=params, timeout=self.timeout
                )
                if response.status_code == 429 and attempt < self.max_retries:
                    time.sleep(2 ** attempt)
                    continue
                response.raise_for_status()
                payload = response.json()
                result = payload.get("chart", {}).get("result")
                if not result:
                    error = payload.get("chart", {}).get("error")
                    raise ValueError(f"Risposta Yahoo vuota: {error}")
                return self._result_to_frame(result[0])
            except (requests.RequestException, ValueError, KeyError, TypeError) as error:
                last_error = error
                # Simbolo sbagliato o sconosciuto (404 e simili): riprovare non serve
                rifiutato = (isinstance(error, requests.HTTPError) and error.response is not None
                             and 400 <= error.response.status_code < 500)
                if attempt < self.max_retries and not rifiutato:
                    time.sleep(2 ** attempt)
                    continue
                break

        raise RuntimeError(
            f"Impossibile scaricare lo storico Yahoo per {symbol}: {last_error}"
        )

    @staticmethod
    def _result_to_frame(result: Dict[str, Any]) -> pd.DataFrame:
        timestamps = result.get("timestamp") or []
        quote = (result.get("indicators", {}).get("quote") or [{}])[0]
        series = pd.DataFrame(
            {
                "ts": pd.to_datetime(timestamps, unit="s", utc=True),
                "price": pd.to_numeric(pd.Series(quote.get("close") or [None] * len(timestamps)),
                                       errors="coerce"),
            }
        ).dropna()
        series = series[series["price"] > 0]
        return series.sort_values("ts").reset_index(drop=True)
