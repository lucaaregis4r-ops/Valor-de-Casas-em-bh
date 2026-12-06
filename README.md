# Moradia BH

Observatório cartográfico do mercado residencial de Belo Horizonte. O site estático apresenta ambientes separados:

- **Mosaico:** mapa das 34 cidades da RMBH com escolha entre a mediana do preço por m² e a mediana do valor total; BH, Contagem, Betim e Nova Lima abrem bairros ou áreas, e as demais cidades abrem uma grade de regiões internas.
- **Atlas:** abre nos anúncios ativos de aluguel e compara tendências recentes e preços por bairro com a média das coletas anteriores; mantém como referência as vendas de 2021 e 2026, a variação histórica e as camadas de aluguel da base 2026.
- **Mercado Agora:** anúncios ativos de aluguel, eventos e agregados das coletas recentes, com data e comparação opcional entre coletas. Na oferta ativa mais recente, o mapa pode colorir os anúncios pelo total mensal anunciado (aluguel + condomínio + IPTU), pelo aluguel pedido ou pelo aluguel/m²; uma faixa mínima e máxima mostra os anúncios correspondentes no mapa. Três anúncios abaixo das medianas do bairro e da cidade, comparados pelo custo total por m² entre imóveis do mesmo tipo, têm links diretos para as ofertas.
- **Bairros:** índice e perfis que mostram o histórico de venda e a oferta atual de aluguel em blocos distintos.
- **Metodologia:** fontes, períodos e limites de interpretação.

## Uma visão do Mosaico

![Mapa do Mosaico de Moradia BH com medianas por bairro](docs/screenshots/moradia-bh-mosaico-2026.png)

Captura de 21/10/2026. Áreas cinzas indicam amostra insuficiente; os valores representam anúncios, não avaliações dos imóveis.

A navegação usa fragmentos (`#/atlas`, `#/agora`, `#/bairro/santa-tereza`) para funcionar no GitHub Pages sem configuração de servidor. Para pré-visualizar localmente:

```bash
python3 -m http.server 8000
```

Abra `http://localhost:8000`. Abrir o HTML diretamente como arquivo pode impedir o carregamento dos JSONs.

O frontend está em `index.html` e `assets/css/app.css`. `assets/js/app.js` concentra as camadas do Atlas e a navegação; `daily-market.js` contém o Mercado Agora; `neighborhoods.js` contém índice, perfis e comparação de bairros. `map.js`, `filters.js`, `statistics.js` e `public-data.js` compartilham mapa, filtros, cálculos e carregamento. O pipeline de coleta permanece em `pipeline/`.

## Mosaico metropolitano

A página **Mapa** usa os limites das 34 cidades do conjunto [Municípios RMBH da Fundação João Pinheiro/PBH](https://ckan.pbh.gov.br/dataset/municipio-rmbh), recurso `20260101_municipio_rmbh`, e os limites de 493 bairros, conjuntos e vilas de BH do [Bairro Popular da PBH/Prodabel](https://ckan.pbh.gov.br/dataset/bairro-popular), recurso `20240902_bairro_popular`, ambos CC BY. Para Contagem, usa 251 áreas da [camada de bairros/loteamentos da prefeitura](https://geoprocessamento.contagem.mg.gov.br/arcgis/rest/services/SIGM_BD_Publico/Divisao_Territorial_Publico/FeatureServer/0), incluindo áreas não aprovadas na própria base. Para Betim, usa 339 bairros do [mapa municipal de março de 2026](https://www.betim.mg.gov.br/portal/secretarias-paginas/308/cartografia/). Para Nova Lima, usa 138 áreas da [proposta de limites da prefeitura](https://services3.arcgis.com/8p5P2iPRkT0RXnI3/arcgis/rest/services/Proposta_de_Limite_de_Bairros/FeatureServer/0). As malhas foram convertidas para GeoJSON (EPSG:4326). BH, Contagem, Betim e Nova Lima têm células de 400 m recortadas pelos bairros/áreas; as outras cidades têm células de 1 km recortadas pelo município. A grade municipal não representa bairros oficiais. Os arquivos publicados estão em `data/geography/`; `assets/js/mosaic.js` cruza as coordenadas dos anúncios com as malhas durante o carregamento do site.

Escolha **Mercado**, **Valor exibido** e **Cidade** nessa ordem; depois clique num bairro/área ou use o seletor **Bairro ou área** para ver suas regiões de 400 m em BH, Contagem, Betim e Nova Lima. O caminho acima do mapa permite voltar à cidade ou à RMBH. O mercado alterna venda 2021, venda 2026, aluguel da base 2026 e aluguel ativo. O valor exibido alterna a mediana do preço pedido por m² e a mediana do valor total. Na venda, o total é o preço pedido do imóvel; no aluguel histórico, é o aluguel mensal pedido; no aluguel ativo, é o total mensal anunciado (aluguel + condomínio + IPTU informados). O valor total varia também com o tamanho dos imóveis. Cidades e bairros precisam de pelo menos 5 anúncios e células de pelo menos 3 para receber cor. Pontos com coordenadas podem ser exibidos no detalhe. Anúncios do Mercado Agora com `location_precision=neighborhood` entram apenas no total da cidade ou do bairro, sem criar uma falsa distribuição dentro da grade. A posição informada por uma fonte também pode ser aproximada; confira o endereço original antes de interpretar uma célula como localização exata.

A classificação segue anúncio → coordenadas → polígono do município → polígono do bairro → célula interna. O nome do bairro escrito no anúncio não precisa constar na malha: quando a coordenada cai em um polígono, a classificação usa esse polígono. Para posições explicitamente aproximadas pelo bairro, o nome informado só é usado como alternativa quando a coordenada não encontra um polígono. O mapa informa quantos anúncios ficam fora da malha metropolitana, quantos entram em BH mas não caem em um bairro e quantos entram no bairro mas não em uma célula; esses anúncios continuam nos totais da área mais ampla em que foi possível localizá-los.

No detalhe de um bairro, as células são translúcidas para manter as ruas legíveis. A escala de cores usa os preços mínimo e máximo das células com amostra **dentro do bairro selecionado**; uma mesma cor em bairros distintos não implica o mesmo preço. As três regiões de maior mediana aparecem numeradas e no ranking abaixo do mapa, com aproximação por clique. Os pontos individuais ficam ocultos inicialmente e podem ser ativados no detalhe. Um mapa de calor por densidade de anúncios foi evitado porque destacaria concentração de ofertas, que não equivale necessariamente às regiões mais caras.

A [camada de Nova Lima no GeoPNL](https://services3.arcgis.com/8p5P2iPRkT0RXnI3/arcgis/rest/services/Proposta_de_Limite_de_Bairros/FeatureServer/0) informa em todos os registros que os limites são uma **proposta ainda não validada**. O mapa usa a camada para explorar preços, com essa ressalva visível. Anúncios dentro do município que não caem nas áreas propostas continuam no total municipal.

Para atualizar a malha, baixe o CSV da PBH e execute:

```bash
.venv/bin/python -m pip install shapely pyproj
.venv/bin/python scripts/build_bh_mosaic.py 20240902_bairro_popular.csv
.venv/bin/python scripts/build_rmbh_mosaic.py 20260101_municipio_rmbh.csv
.venv/bin/python -m pip install pyshp
.venv/bin/python scripts/build_metro_neighborhoods.py contagem.geojson BAIRROS_SIRGAS_MAR_2026.zip nova_lima.geojson
```

Os scripts geram as seis malhas GeoJSON; `shapely`, `pyproj` e `pyshp` são dependências apenas dessa etapa de geração, não do site publicado. Os GeoJSONs de Contagem e Nova Lima são obtidos pelos FeatureServers acima, com `outFields=*`, `outSR=4326` e `f=geojson`; o ZIP de Betim está na seção **Mapa de Bairros** da página da prefeitura.

As bases históricas ficam em `data/baseline/2021.json` e `2026.json`. Os snapshots de anúncios e os agregados diários ficam em `data/public/`. O Atlas compara medianas de anúncios de **venda**; o Mercado Agora descreve principalmente anúncios observados de **aluguel**. Essas medidas não formam uma única série temporal. Amostras insuficientes são identificadas nos perfis e na comparação.

O coletor mantém o histórico local em PostgreSQL e atualiza os JSONs públicos usados pelo site.

O sitemap de anúncios do QuintoAndar pode ficar desatualizado. Para encontrar parte dos anúncios recentes, a coleta também consulta suas páginas públicas de busca em Belo Horizonte, Contagem, Betim e Nova Lima. Ela passou a consultar também as páginas de apartamentos para alugar do [ZAP Imóveis](https://www.zapimoveis.com.br/aluguel/apartamentos/mg+belo-horizonte/) e do [Chaves na Mão](https://www.chavesnamao.com.br/apartamentos-para-alugar/mg-belo-horizonte/). Os portais publicam os dados dos anúncios em JSON-LD; a coleta lê esses dados sem depender de API autenticada.

Nos três portais, os anúncios encontrados na página pública de busca são acompanhados nas coletas seguintes, mesmo que deixem a primeira página. A descoberta continua sendo uma amostra e não representa todos os anúncios disponíveis no mercado. O filtro entre fontes só remove um anúncio da lista pública quando encontra o mesmo endereço completo, área e número de quartos compatíveis e preço pedido dentro de 12%; anúncios sem endereço completo permanecem separados para evitar juntar apartamentos diferentes do mesmo bairro ou prédio. A contagem removida fica em `meta.json` como `current_duplicates_removed`. Bloqueios de acesso não são contornados; erros temporários em páginas de anúncios recebem uma nova tentativa.

O painel conta uma retirada quando um imóvel observado como disponível passa a ser informado como indisponível; a confirmação repetida nos dias seguintes não gera novas retiradas. Os dias indicam o tempo de acompanhamento pelo observatório, que pode ser menor que o tempo de publicação real. O total anunciado soma aluguel, condomínio e IPTU quando informados: outras taxas podem existir no anúncio original.

## Execução diária neste computador

O agendamento roda às 03:00 no fuso horário do sistema (`America/Sao_Paulo`). A coleta pode levar até 4 horas antes de ser interrompida; o computador precisa permanecer ligado e conectado à internet. O PostgreSQL roda em um contêiner Docker local, limitado a `127.0.0.1`, com volume persistente.

Na primeira configuração, o usuário local cria `.env` a partir de `.env.example`, define uma senha longa para o banco e executa:

```bash
docker compose up -d postgres
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
scripts/run_local_daily.sh
```

O script aplica o esquema, coleta e valida anúncios do QuintoAndar, ZAP e Chaves na Mão, gera `data/public/*.json`, registra apenas esses artefatos e o cache geográfico no Git, e envia atualizações para `main`. O GitHub Pages publica o site a partir da branch `main`. Os portais complementares usam `PORTAL_DELAY_SECONDS`, `PORTAL_MAX_DURATION_SECONDS` e `PORTAL_MIN_RECORDS` para controlar intervalo, duração máxima por fonte e mínimo aceito.

Para consultar o log do agendamento:

```bash
tail -f logs/local_daily.log
```

O histórico completo fica no volume Docker `observatorio_postgres_data`; não é versionado no Git. `.env` também é local e ignorado pelo Git.

## Rodar manualmente

Clique em `Executar coleta manual.sh` na pasta do projeto ou no atalho `Executar coleta Moradia BH` na área de trabalho. Uma janela de terminal mostra o andamento e mantém o resultado visível até você pressionar Enter. O registro fica em `logs/manual_*.log`.

Durante a coleta, o terminal mostra cada anúncio lido com ID, bairro e aluguel. Os dados só são publicados depois que o lote completo passa pela validação.
Para interromper uma execução manual, pressione `Ctrl+C` no terminal. A interrupção é registrada no histórico; uma nova execução começa do início.

Também é possível executar no terminal:

```bash
./Executar\ coleta\ manual.sh
```

As opções da coleta e seus limites podem ser ajustados em `.env`. Uma coleta rejeitada não substitui os dados aceitos anteriormente; o script ainda exporta e envia o estado de saúde da fonte.
