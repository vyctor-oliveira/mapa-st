# Mapa de Serra Talhada (Git Scraping)

Monitoramento diário automático via [git scraping](https://simonwillison.net/2020/Oct/9/git-scraping/) do mapa oficial **Mapa de Logradouros, Bairros e Perímetro de Serra Talhada/PE** publicado no Google My Maps.

- **Fonte KML/KMZ:** https://www.google.com/maps/d/kml?mid=1c2ju_HcCjBugKl4mwtXQ9lET2bHofd1O
- **Frequência:** diária às 06:23 UTC (03:23 BRT) via GitHub Actions (`.github/workflows/scrape.yml`), além de execução manual via *Run workflow*.

## Como funciona

1. [`scripts/scrape.py`](scripts/scrape.py) baixa o arquivo KMZ/KML do Google My Maps (sem dependências externas — apenas biblioteca padrão do Python 3).
2. Cada camada (`<Folder>`) do KML é convertida em um arquivo GeoJSON válido (RFC 7946) salvo em `data/layers/<camada>.geojson`, com:
   - normalização de valores numéricos serializados em notação científica pelo Google My Maps (ex.: `5.69034E7` → `"56903400"` em CEPs e `5.0` → `"5"` em códigos);
   - ordenação determinística das feições e formatação amigável para `git diff` (e visualização direta de mapa/diff no GitHub);
   - remoção automática de arquivos de camadas que eventualmente deixem de existir no mapa;
   - `data/metadata.json` com metadados e contagem de feições por camada (sem timestamps artificiais, garantindo commits apenas quando o mapa realmente muda).
3. [`scripts/commit_message.py`](scripts/commit_message.py) compara as camadas atuais com o último commit (`HEAD`) e gera uma mensagem de commit descritiva indicando exatamente o que mudou:
   - camadas adicionadas ou removidas;
   - feições adicionadas (`+`), removidas (`-`), renomeadas (`"Antigo" → "Novo"`) ou modificadas (`~`), detalhando quais atributos mudaram e se a geometria foi alterada.

## Camadas exportadas

Os arquivos ficam em [`data/layers/`](data/layers/) (com índice em [`data/metadata.json`](data/metadata.json)):

- `data/layers/bairros.geojson`
- `data/layers/loteamentos.geojson`
- `data/layers/logradouros.geojson`
- `data/layers/perimetro-urbano.geojson`
- `data/layers/distritos.geojson`
- `data/layers/municipio.geojson`
- `data/layers/municipios-limitrofes.geojson`

## Execução local

```bash
# Baixar o mapa atual e atualizar data/
python3 scripts/scrape.py

# Visualizar o resumo das alterações em relação ao HEAD
python3 scripts/commit_message.py

# Rodar os testes unitários
python3 -m unittest discover -s tests -v
```
