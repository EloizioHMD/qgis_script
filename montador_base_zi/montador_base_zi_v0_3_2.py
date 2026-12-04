# -*- coding: utf-8 -*-
"""
===============================================================================
Montador de Base Territorial da Zona de Interesse (ZI)
Fases 1 a 3 - Zona de interesse, catálogo, diagnóstico e base temática
Versão: 0.3.2
Autor: Eloízio Dantas
QGIS: 3.34 LTR ou superior (desenvolvido para 3.44)

FASE 1 - Zona de interesse
- gera nova ZI a partir de uma ou mais camadas de imóveis (CRS diversos)
  OU reutiliza uma ZI existente (pasta ZI_..._v00X);
- SIRGAS 2000 / UTM (fuso automático pelo centro dos imóveis ou manual);
- envoltória por casca convexa, buffer (padrão 2.000 m) e faixas;
- áreas e perímetros elipsoidais (GRS80);
- grava dados/00_zona_interesse.gpkg em pasta versionada.

FASE 2 - Catálogo e diagnóstico
- lista as camadas vetoriais do projeto (exceto imóveis e o próprio pacote);
- sugere tema (01 a 08 e 99) pelo grupo do painel e pelo nome da camada;
- sugere o modo (Recortar / Extrair inteiras) pelo tema;
- diagnostica, SEM GRAVAR NAS CAMADAS, quantas feições de cada camada
  intersectam os imóveis, ficam somente no entorno ou não ocorrem na ZI;
- grava diagnostico_zi.csv na pasta do pacote;
- salva e carrega receitas JSON (camada -> tema, modo, nome, fonte, escala).

Não altera as camadas originais. Nunca sobrescreve pastas ou relatórios.
Serviços web (WFS, ArcGIS REST, OGC API) ficam fora desta versão.

FASE 3 - Base temática
- recorta (ou extrai inteiras) as feições na ZI, reprojeta para o UTM da
  ZI, corrige geometrias só na cópia e acrescenta os campos zi_;
- grava um GPKG por tema em dados/ (camadas sem ocorrência não geram tabela);
- atualiza a tabela resumo_tematico em 00_zona_interesse.gpkg.

v0.3.1: APP e Reserva Legal (Código Florestal, Lei 12.651/2012) em tema
próprio (09), separadas das Unidades de Conservação (SNUC, Lei 9.985/2000).
v0.3.2: todas as APPs (inclusive hídricas) no tema 09; tema 02 reúne áreas
protegidas por norma específica (UCs, TIs, quilombolas); cavidades no 06.

Próxima fase (mesmo arquivo):
- Fase 4: projeto QGZ, estilos, inventário, manifesto e hashes.
===============================================================================
"""

# =============================================================================
# 1. IMPORTAÇÕES
# =============================================================================

import csv
import gc
import json
import math
import os
import re
import shutil
import time
import unicodedata
from collections import Counter
from datetime import datetime

from qgis.core import (
    Qgis,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsDistanceArea,
    QgsFeature,
    QgsFeatureRequest,
    QgsFeatureSource,
    QgsField,
    QgsFillSymbol,
    QgsGeometry,
    QgsMessageLog,
    QgsProject,
    QgsRectangle,
    QgsSingleSymbolRenderer,
    QgsVectorFileWriter,
    QgsVectorLayer,
    QgsWkbTypes
)
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QBrush, QColor
from qgis.PyQt.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QProgressDialog,
    QPushButton,
    QRadioButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout
)
from qgis.utils import iface

# A validação final das tabelas usa o GDAL/OGR distribuído com o QGIS.
# Ele abre e FECHA o arquivo explicitamente, evitando bloqueio no Windows.
from osgeo import ogr

# Tipos de campo: a partir do QGIS 3.38 o QgsField usa QMetaType.
if Qgis.QGIS_VERSION_INT >= 33800:
    from qgis.PyQt.QtCore import QMetaType
    T_TEXTO, T_INTEIRO, T_INT64, T_REAL = (
        QMetaType.QString, QMetaType.Int, QMetaType.LongLong, QMetaType.Double
    )
else:
    from qgis.PyQt.QtCore import QVariant
    T_TEXTO, T_INTEIRO, T_INT64, T_REAL = (
        QVariant.String, QVariant.Int, QVariant.LongLong, QVariant.Double
    )

# Tipo de camada vetorial: Qgis.LayerType (3.30+) ou QgsMapLayerType (antigo)
try:
    TIPO_VETOR = Qgis.LayerType.Vector
except AttributeError:
    from qgis.core import QgsMapLayerType
    TIPO_VETOR = QgsMapLayerType.VectorLayer


# =============================================================================
# 2. CONFIGURAÇÕES
# =============================================================================

VERSAO = "0.3.2"
FERRAMENTA = "Montador de Base da Zona de Interesse"
GPKG_ZI = "00_zona_interesse.gpkg"
LOG = "montador_zi.log"

DISTANCIA_PADRAO_M = 2000.0
FAIXAS_PADRAO = "500; 1000"
SEGMENTOS_BUFFER = 24          # segmentos por quarto de círculo
ELIPSOIDE = "GRS80"            # elipsoide do SIRGAS 2000
CRS_GEOGRAFICO = "EPSG:4674"   # SIRGAS 2000 geográfico
DENSIFICAR_M = 50.0            # densificação da ZI antes de mudar de CRS

# Fusos UTM do território brasileiro
FUSOS_SUL = range(17, 26)      # 17S a 25S -> EPSG:31977 a 31985
FUSOS_NORTE = range(18, 23)    # 18N a 22N -> EPSG:31972 a 31976

LIMITACOES = (
    "Base técnica e cartográfica. A zona de interesse não equivale a área de "
    "influência regulatória (AID/AII) sem definição em estudo ou norma. "
    "Exatidão posicional limitada à das fontes dos imóveis."
)

# -----------------------------------------------------------------------------
# Temas, modos e regras de sugestão (EDITÁVEIS)
# -----------------------------------------------------------------------------

TEMAS = {
    "01_fundiario": "01 - Fundiário",
    "02_areas_protegidas": "02 - Áreas protegidas por norma específica (UCs, TIs, quilombolas)",
    "03_recursos_hidricos": "03 - Recursos hídricos",
    "04_mineracao": "04 - Mineração",
    "05_infraestrutura_logistica": "05 - Infraestrutura e logística",
    "06_meio_fisico": "06 - Meio físico",
    "07_uso_cobertura": "07 - Uso e cobertura do solo",
    "08_socioeconomico_patrimonio": "08 - Socioeconômico e patrimônio",
    "09_app_reserva_legal": "09 - APP e Reserva Legal (Código Florestal)",
    "99_outros": "99 - Outros",
}
TEMA_OUTROS = "99_outros"
CODIGO_TEMA = {chave[:2]: chave for chave in TEMAS}

MODOS = {"RECORTAR": "Recortar", "EXTRAIR": "Extrair inteiras"}

# Modo sugerido por tema: feições com identidade própria (imóvel, UC,
# processo minerário) são extraídas inteiras; feições contínuas são recortadas.
MODO_PADRAO = {
    "01_fundiario": "EXTRAIR",
    "02_areas_protegidas": "EXTRAIR",
    "03_recursos_hidricos": "RECORTAR",
    "04_mineracao": "EXTRAIR",
    "05_infraestrutura_logistica": "RECORTAR",
    "06_meio_fisico": "RECORTAR",
    "07_uso_cobertura": "RECORTAR",
    "08_socioeconomico_patrimonio": "EXTRAIR",
    "09_app_reserva_legal": "RECORTAR",
    "99_outros": "RECORTAR",
}

# Palavras-chave sem acento e em minúsculas.
# Palavras com até 4 letras precisam coincidir com a palavra inteira do nome
# (ex.: "uc", "ti", "car", "mina" - assim "minas_gerais" não vira mineração);
# as de 5 letras ou mais valem também como prefixo
# (ex.: "hidrograf" reconhece "hidrografia" e "hidrografica").
PALAVRAS_CHAVE = {
    "01_fundiario": [
        "car", "sicar", "sigef", "snci", "incra", "imovel", "imoveis",
        "fundiari", "propriedad", "gleba", "glebas", "assentament", "lote",
        "lotes", "loteament", "cadastr", "matricul",
    ],
    "02_areas_protegidas": [
        "uc", "ucs", "cnuc", "conservac", "ti", "indigen", "quilomb",
        "rppn", "apa", "parna",
        "flona", "rebio", "esec", "amortec", "icmbio", "funai",
        "protegid", "mosaico", "resex", "rds", "revis", "mona", "arie",
        "biologic", "extrativist", "refugio", "snuc",
    ],
    "03_recursos_hidricos": [
        "hidrograf", "hidric", "rio", "rios", "curso", "cursos", "drenag",
        "nascent", "massa", "dagua", "agua", "aguas", "lago", "lagos",
        "lagoa", "represa", "reservatori", "bacia", "bacias", "ottobac",
        "otto", "ana", "outorga", "poco", "pocos", "aquifer", "hidrogeolog",
        "siagas", "cnarh", "varzea", "barrag", "snisb",
    ],
    "04_mineracao": [
        "sigmine", "anm", "dnpm", "processo", "processos", "mina", "minera",
        "lavra", "jazid", "garimp", "pedreira", "sigbm", "rejeit", "calcari",
        "cava", "cavas",
    ],
    "05_infraestrutura_logistica": [
        "rodovi", "estrad", "ferrovi", "ferrea", "dnit", "antt", "lt",
        "transmiss", "subestac", "duto", "dutos", "gasodut", "oleodut",
        "minerodut", "porto", "portos", "portuari", "aeroport", "aerodrom",
        "energia", "eolic", "solar", "fotovolt", "pch", "uhe", "cgh", "ute",
        "aneel", "sigel", "torre", "torres", "telecom", "logistic",
        "armazem", "terminal", "viari", "acesso", "acessos", "ponte",
        "pontes", "infraestrut",
    ],
    "06_meio_fisico": [
        "geolog", "geomorf", "pedolog", "solos", "litolog", "relevo",
        "declivid", "altimetr", "hipsometr", "curvas", "topograf", "clima",
        "climat", "precipit", "pluviom", "carst", "geotecn", "suscetib",
        "sismic", "cprm", "sgb", "geodiversid", "fisico",
        "cavidad", "cavern", "cecav", "espeleo", "canie",
    ],
    "07_uso_cobertura": [
        "uso", "cobertura", "mapbiomas", "vegetac", "fitofision", "desmat",
        "prodes", "deter", "queimad", "focos", "floresta", "florestal",
        "pastag", "agricult", "silvicult", "remanesc", "antropic",
    ],
    "08_socioeconomico_patrimonio": [
        "municip", "censit", "setores", "localidad", "comunidad", "povoad",
        "distrito", "distritos", "urban", "bairro", "bairros", "escola",
        "escolas", "saude", "hospital", "iphan", "arqueolog", "patrimon",
        "tombad", "populac", "aglomerad", "edificac", "cnefe", "uf",
        "socioeconom",
    ],
}

# Separação jurídica: UCs (SNUC, Lei 9.985/2000) ficam no tema 02;
# APP, Reserva Legal e uso restrito (Código Florestal, Lei 12.651/2012)
# ficam no tema 09 e nunca são misturadas com o SNUC.
# Tema 02 = áreas protegidas por norma específica (ato de criação,
# demarcação ou titulação): UCs, TIs e territórios quilombolas.
# Tema 09 = proteção por regra geral do Código Florestal: todas as APPs
# (inclusive hídricas), Reserva Legal e uso restrito. O tema 03 fica só
# com a hidrografia física. Para voltar a mandar as APPs hídricas ao 03,
# mude APP_HIDRICA_NO_TEMA_03 para True.
APP_HIDRICA_NO_TEMA_03 = False
TEMA_CODIGO_FLORESTAL = "09_app_reserva_legal"
PALAVRAS_APP_HIDRICA = [
    "nascent", "rio", "rios", "curso", "cursos", "hidric", "hidrograf",
    "margem", "margens", "lago", "lagos", "lagoa", "lagoas", "reservatori",
    "vereda", "veredas", "drenag", "massa", "dagua", "agua", "aguas",
    "represa", "olho",
]

# Provedores de serviços web, fora da v1
PROVEDORES_WEB = {"wfs", "arcgisfeatureserver", "oapif", "sensorthings"}

# Apresentação do diagnóstico
RESULTADOS = {
    "INTERSECTA_IMOVEL": ("Intersecta imóvel", "#f4c7c3"),
    "SOMENTE_ENTORNO": ("Somente entorno", "#fce8b2"),
    "SEM_OCORRENCIA": ("Sem ocorrência", "#e0e0e0"),
    "ERRO": ("Erro", "#f9cb9c"),
    "BLOQUEADA": ("Bloqueada", "#ffffff"),
}

CAMPOS_CSV = [
    "pacote", "data_diagnostico", "crs_zi", "distancia_zi_m", "camada",
    "tema", "modo", "nome_saida", "geometria", "crs_origem", "provedor",
    "origem", "filtro", "feicoes_total", "feicoes_na_zi",
    "feicoes_intersecta_imovel", "feicoes_somente_entorno", "resultado",
    "indice_espacial", "geometrias_invalidas_tratadas", "geometrias_vazias",
    "erros_geometria", "tempo_s", "fonte", "escala", "data_base",
    "observacoes",
]


# =============================================================================
# 3. FUNÇÕES UTILITÁRIAS
# =============================================================================

class PastaMantida(Exception):
    """Dados gravados, mas a pasta temporária não pôde ser renomeada."""


def agora():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def sem_acentos(texto):
    return "".join(
        c for c in unicodedata.normalize("NFKD", str(texto))
        if not unicodedata.combining(c)
    )


def normalizar(texto, maiusculo=False, limite=60):
    """Gera nomes seguros para pastas e tabelas."""
    texto = re.sub(r"[^A-Za-z0-9]+", "_", sem_acentos(texto))
    texto = re.sub(r"_+", "_", texto).strip("_") or "camada"
    if texto[0].isdigit():
        texto = "p_" + texto
    texto = texto.upper() if maiusculo else texto.lower()
    return texto[:limite].rstrip("_")


def nome_projeto():
    arquivo = QgsProject.instance().fileName()
    base = os.path.splitext(os.path.basename(arquivo))[0] if arquivo else "PROJETO"
    return normalizar(base, True, 50)


def numero_br(valor, casas):
    texto = f"{valor:,.{casas}f}"
    return texto.replace(",", "X").replace(".", ",").replace("X", ".")


def logar(arquivo, mensagem):
    linha = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {mensagem}"
    print(linha)
    try:
        os.makedirs(os.path.dirname(arquivo), exist_ok=True)
        with open(arquivo, "a", encoding="utf-8") as f:
            f.write(linha + "\n")
    except OSError as e:
        print(f"Aviso: não foi possível gravar o log ({e}).")


def proxima_pasta(destino, base):
    """Retorna nome, pasta final e pasta temporária sem conflito."""
    data = datetime.now().strftime("%Y%m%d")
    n = 1
    while True:
        nome = f"ZI_{base}_{data}_v{n:03d}"
        final = os.path.normpath(os.path.join(destino, nome))
        temp = final + "_EM_MONTAGEM"
        if not os.path.exists(final) and not os.path.exists(temp):
            return nome, final, temp
        n += 1


def proximo_arquivo(pasta, base, extensao):
    """diagnostico_zi.csv, diagnostico_zi_02.csv, ... sem sobrescrever."""
    caminho = os.path.join(pasta, base + extensao)
    n = 2
    while os.path.exists(caminho):
        caminho = os.path.join(pasta, f"{base}_{n:02d}{extensao}")
        n += 1
    return caminho


def valor_json(valor):
    """Converte atributos do QGIS para tipos aceitos pelo JSON."""
    if valor is None:
        return None
    try:
        if hasattr(valor, "isNull") and valor.isNull():
            return None
    except Exception:
        pass
    if isinstance(valor, (str, int, float, bool)):
        return valor
    if hasattr(valor, "toString"):
        try:
            return valor.toString(Qt.ISODate)
        except Exception:
            try:
                return valor.toString()
            except Exception:
                pass
    return str(valor)


def chave_origem(fonte):
    """Normaliza a origem de uma camada para comparação entre execuções."""
    return str(fonte or "").strip().replace("\\", "/").lower()


def caminho_da_fonte(fonte):
    """Parte de arquivo de uma origem OGR ('arquivo.gpkg|layername=x')."""
    return str(fonte or "").split("|")[0].strip()


def dentro_da_pasta(fonte, pasta):
    caminho = caminho_da_fonte(fonte)
    if not caminho or not os.path.isabs(caminho):
        return False
    a = os.path.normcase(os.path.normpath(caminho))
    b = os.path.normcase(os.path.normpath(pasta))
    return a == b or a.startswith(b + os.sep)


def tipo_geometria(camada):
    t = QgsWkbTypes.geometryType(camada.wkbType())
    if t == QgsWkbTypes.PointGeometry:
        return "Ponto"
    if t == QgsWkbTypes.LineGeometry:
        return "Linha"
    if t == QgsWkbTypes.PolygonGeometry:
        return "Polígono"
    return "Desconhecida"


# =============================================================================
# 4. CRS DE CÁLCULO E SAÍDA (SIRGAS 2000 / UTM)
# =============================================================================

def numero_fuso(longitude):
    return max(1, min(int(math.floor((longitude + 180.0) / 6.0)) + 1, 60))


def crs_utm(zona, hemisferio):
    """Cria o CRS SIRGAS 2000 / UTM e confere a descrição retornada."""
    codigo = (31960 if hemisferio == "S" else 31954) + zona
    crs = QgsCoordinateReferenceSystem(f"EPSG:{codigo}")
    esperado = f"zone {zona}{hemisferio}".lower()
    if not crs.isValid() or esperado not in crs.description().lower():
        raise Exception(
            f"Não foi possível confirmar o CRS SIRGAS 2000 / UTM "
            f"{zona}{hemisferio} (EPSG:{codigo})."
        )
    return crs


def escolher_crs(extensao, fuso_escolhido):
    """CRS de cálculo pelo centro da extensão dos imóveis (SIRGAS 2000 geográfico)."""
    if extensao.width() <= 0 and extensao.height() <= 0:
        raise Exception("A extensão dos imóveis é vazia.")

    lon, lat = extensao.center().x(), extensao.center().y()
    if not (-180 <= lon <= 180 and -90 <= lat <= 90):
        raise Exception(
            "As coordenadas dos imóveis ficaram fora do intervalo geográfico.\n\n"
            "Verifique se o CRS das camadas de imóveis está corretamente definido."
        )

    zona_sug = numero_fuso(lon)
    hem_sug = "S" if lat < 0 else "N"
    avisos = []

    z_min = numero_fuso(extensao.xMinimum())
    z_max = numero_fuso(extensao.xMaximum())
    if z_min != z_max:
        avisos.append(
            f"Os imóveis se estendem pelos fusos {z_min} a {z_max}. "
            "Fora do fuso adotado a distorção de escala é maior; para o buffer "
            "o efeito é pequeno, mas fica registrado nos metadados."
        )
    if extensao.yMinimum() < 0 < extensao.yMaximum():
        avisos.append("Os imóveis cruzam a linha do Equador.")

    if fuso_escolhido:
        zona, hem = fuso_escolhido
        motivo = f"Escolhido pelo usuário (sugestão automática: {zona_sug}{hem_sug})"
        if (zona, hem) != (zona_sug, hem_sug):
            avisos.append(
                f"O fuso escolhido ({zona}{hem}) difere do sugerido "
                f"({zona_sug}{hem_sug})."
            )
    else:
        zona, hem = zona_sug, hem_sug
        validos = FUSOS_SUL if hem == "S" else FUSOS_NORTE
        if zona not in validos:
            raise Exception(
                f"O fuso calculado ({zona}{hem}) está fora do território "
                "brasileiro.\n\nVerifique o CRS das camadas de imóveis ou "
                "escolha o fuso manualmente."
            )
        motivo = (
            "Automático: centro da extensão dos imóveis "
            f"(lon {lon:.5f}, lat {lat:.5f})"
        )

    return crs_utm(zona, hem), motivo, avisos


# =============================================================================
# 5. LEITURA E PREPARAÇÃO DOS IMÓVEIS (FASE 1)
# =============================================================================

def camadas_poligonais():
    return sorted(
        [
            c for c in QgsProject.instance().mapLayers().values()
            if c.type() == TIPO_VETOR
            and c.isValid()
            and c.isSpatial()
            and QgsWkbTypes.geometryType(c.wkbType()) == QgsWkbTypes.PolygonGeometry
        ],
        key=lambda c: c.name().lower()
    )


def ler_imoveis(camadas, somente_selecionadas, prog):
    """Lê as feições e calcula a extensão em SIRGAS 2000 geográfico."""
    registros = []
    vazias = 0
    crs_geo = QgsCoordinateReferenceSystem(CRS_GEOGRAFICO)
    extensao = QgsRectangle()
    extensao.setMinimal()

    for camada in camadas:
        tr = QgsCoordinateTransform(
            camada.crs(), crs_geo, QgsProject.instance().transformContext()
        )
        nomes = camada.fields().names()
        feicoes = (
            camada.getSelectedFeatures() if somente_selecionadas
            else camada.getFeatures()
        )
        for feicao in feicoes:
            prog.passo(f"Lendo imóveis: {camada.name()}")
            geometria = feicao.geometry()
            if geometria is None or geometria.isNull() or geometria.isEmpty():
                vazias += 1
                continue
            try:
                caixa = tr.transformBoundingBox(geometria.boundingBox())
            except Exception:
                raise Exception(
                    f"Falha ao transformar a feição {feicao.id()} da camada "
                    f"'{camada.name()}'.\n\nVerifique o CRS da camada."
                )
            extensao.combineExtentWith(caixa)
            registros.append({
                "camada": camada,
                "fid": feicao.id(),
                "atributos": {n: valor_json(feicao[n]) for n in nomes},
                "geometria": QgsGeometry(geometria)
            })
    return registros, vazias, extensao


def preparar_geometrias(registros, crs_calc, prog):
    """Reprojeta as cópias, remove Z/M, corrige inválidas só na cópia, multi."""
    contexto = QgsProject.instance().transformContext()
    transformacoes = {}
    corrigidas = 0
    descartadas = []
    validos = []

    for r in registros:
        prog.passo("Reprojetando e validando imóveis...")
        camada = r["camada"]
        if camada.id() not in transformacoes:
            transformacoes[camada.id()] = QgsCoordinateTransform(
                camada.crs(), crs_calc, contexto
            )

        g = QgsGeometry(r["geometria"])
        try:
            resultado = g.transform(transformacoes[camada.id()])
        except Exception:
            resultado = None
        if resultado != Qgis.GeometryOperationResult.Success:
            raise Exception(
                f"Falha ao reprojetar a feição {r['fid']} de '{camada.name()}' "
                f"para {crs_calc.authid()}."
            )

        g.get().dropZValue()
        g.get().dropMValue()

        corrigida = False
        if not g.isGeosValid():
            g = g.makeValid()
            if (
                g is not None and not g.isNull() and not g.isEmpty()
                and QgsWkbTypes.geometryType(g.wkbType()) != QgsWkbTypes.PolygonGeometry
            ):
                g = g.convertToType(QgsWkbTypes.PolygonGeometry, True)
            if g is None or g.isNull() or g.isEmpty() or not g.isGeosValid():
                descartadas.append(f"{camada.name()} (fid {r['fid']})")
                continue
            corrigida = True
            corrigidas += 1

        g.convertToMultiType()
        r["geometria_calc"] = g
        r["corrigida"] = corrigida
        validos.append(r)

    return validos, corrigidas, descartadas


# =============================================================================
# 6. ENVOLTÓRIA, ZONA DE INTERESSE E FAIXAS (FASE 1)
# =============================================================================

def medidor(crs):
    d = QgsDistanceArea()
    d.setSourceCrs(crs, QgsProject.instance().transformContext())
    d.setEllipsoid(ELIPSOIDE)
    if not d.willUseEllipsoid():
        raise Exception(f"Não foi possível ativar a medição elipsoidal ({ELIPSOIDE}).")
    return d


def medir(d, geometria):
    """Com elipsoide ativo, a área sai em m² e o perímetro em m."""
    return abs(d.measureArea(geometria)) / 10000.0, abs(d.measurePerimeter(geometria))


def geometria_ok(g, contexto):
    if g is None or g.isNull() or g.isEmpty():
        raise Exception(f"A geração da {contexto} resultou em geometria vazia.")
    if not g.isGeosValid():
        raise Exception(f"A geração da {contexto} resultou em geometria inválida.")
    return g


def construir_zona(geometrias, distancia, limites):
    """União -> casca convexa -> buffer -> faixas a partir da borda da envoltória."""
    uniao = geometria_ok(
        geometrias[0] if len(geometrias) == 1 else QgsGeometry.unaryUnion(geometrias),
        "união dos imóveis"
    )
    envoltoria = geometria_ok(uniao.convexHull(), "envoltória")
    zi = geometria_ok(envoltoria.buffer(distancia, SEGMENTOS_BUFFER), "zona de interesse")

    faixas = []
    if limites:
        anterior, d_anterior = envoltoria, 0.0
        for ordem, limite in enumerate(list(limites) + [distancia], 1):
            externo = zi if limite == distancia else envoltoria.buffer(limite, SEGMENTOS_BUFFER)
            anel = geometria_ok(externo.difference(anterior), f"faixa até {limite:.0f} m")
            faixas.append({
                "ordem": ordem,
                "faixa": f"{d_anterior:.0f}-{limite:.0f} m",
                "dist_min_m": d_anterior,
                "dist_max_m": limite,
                "geometria": anel
            })
            anterior, d_anterior = externo, limite

    for g in [uniao, envoltoria, zi] + [f["geometria"] for f in faixas]:
        g.convertToMultiType()
    return uniao, envoltoria, zi, faixas


# =============================================================================
# 7. GRAVAÇÃO E VALIDAÇÃO DO GEOPACKAGE
# =============================================================================

def camada_memoria(nome, tipo, crs, campos):
    uri = "None" if tipo == "None" else f"{tipo}?crs={crs.authid()}"
    camada = QgsVectorLayer(uri, nome, "memory")
    if not camada.isValid():
        raise Exception(f"Falha ao criar a camada temporária '{nome}'.")
    if not camada.dataProvider().addAttributes([QgsField(n, t) for n, t in campos]):
        raise Exception(f"Falha ao criar os campos de '{nome}'.")
    camada.updateFields()
    return camada


def preencher(camada, linhas):
    """linhas: lista de (geometria ou None, lista de atributos)."""
    feicoes = []
    for geometria, atributos in linhas:
        f = QgsFeature(camada.fields())
        if geometria is not None:
            f.setGeometry(geometria)
        f.setAttributes(atributos)
        feicoes.append(f)
    ok, _ = camada.dataProvider().addFeatures(feicoes)
    if not ok:
        raise Exception(f"Falha ao preencher a camada temporária '{camada.name()}'.")
    camada.updateExtents()
    return camada


def gravar(camada, gpkg, tabela, primeira):
    o = QgsVectorFileWriter.SaveVectorOptions()
    o.driverName = "GPKG"
    o.fileEncoding = "UTF-8"
    o.layerName = tabela
    o.actionOnExistingFile = (
        QgsVectorFileWriter.CreateOrOverwriteFile if primeira
        else QgsVectorFileWriter.CreateOrOverwriteLayer
    )
    r = QgsVectorFileWriter.writeAsVectorFormatV3(
        camada, gpkg, QgsProject.instance().transformContext(), o
    )
    if r[0] != QgsVectorFileWriter.NoError:
        raise Exception(f"Falha ao gravar '{tabela}': {r[1] if len(r) > 1 else 'erro OGR'}")


def validar_tabela(gpkg, tabela, esperado, epsg):
    """Reabre a tabela com OGR, confere quantidade e CRS e fecha o arquivo."""
    ds = ogr.Open(gpkg, 0)
    if ds is None:
        raise Exception(f"Não foi possível reabrir {os.path.basename(gpkg)}.")
    lyr = None
    try:
        lyr = ds.GetLayerByName(tabela)
        if lyr is None:
            raise Exception(f"Tabela '{tabela}' não encontrada após a gravação.")
        n = lyr.GetFeatureCount()
        if n != esperado:
            raise Exception(f"Tabela '{tabela}': {n} registro(s) gravado(s), {esperado} esperado(s).")
        if epsg:
            srs = lyr.GetSpatialRef()
            codigo = srs.GetAuthorityCode(None) if srs else None
            if codigo and str(codigo) != str(epsg):
                raise Exception(f"Tabela '{tabela}': CRS EPSG:{codigo}, esperado EPSG:{epsg}.")
    finally:
        lyr = None
        ds = None


def publicar_pasta(pasta_temp, pasta_final):
    """Renomeia a pasta temporária; tenta 3 vezes (bloqueio de arquivo no Windows)."""
    gc.collect()
    for tentativa in range(3):
        try:
            os.rename(pasta_temp, pasta_final)
            return
        except OSError:
            if tentativa == 2:
                raise PastaMantida(
                    "Os dados foram gravados, mas a pasta não pôde ser renomeada "
                    "(arquivo em uso).\n\n"
                    f"Pasta mantida: {pasta_temp}\n\n"
                    "Feche programas que estejam usando a pasta e renomeie-a para:\n"
                    f"{os.path.basename(pasta_final)}"
                )
            time.sleep(1)
            gc.collect()


# =============================================================================
# 8. CARREGAMENTO NO PROJETO
# =============================================================================

def aplicar_estilo(camada, contorno, largura, tracado="solid", preenchimento=None):
    simbolo = QgsFillSymbol.createSimple({
        "color": preenchimento or "0,0,0,0",
        "style": "solid" if preenchimento else "no",
        "outline_color": contorno,
        "outline_width": str(largura),
        "outline_style": tracado
    })
    camada.setRenderer(QgsSingleSymbolRenderer(simbolo))


def carregar_no_projeto(gpkg, nome_grupo, com_faixas):
    projeto = QgsProject.instance()
    grupo = projeto.layerTreeRoot().insertGroup(0, nome_grupo)
    especificacoes = [
        ("imoveis", "Imóveis", dict(contorno="#1a1a1a", largura=0.4, preenchimento="255,190,0,90")),
        ("envoltoria", "Envoltória (casca convexa)", dict(contorno="#0071ae", largura=0.6, tracado="dash")),
        ("zi_faixas", "Faixas de distância", dict(contorno="#7f7f7f", largura=0.3, tracado="dot")),
        ("zona_interesse", "Zona de interesse", dict(contorno="#d7191c", largura=0.8)),
    ]
    zona = None
    for tabela, titulo, estilo in especificacoes:
        if tabela == "zi_faixas" and not com_faixas:
            continue
        camada = QgsVectorLayer(f"{gpkg}|layername={tabela}", titulo, "ogr")
        if not camada.isValid():
            print(f"Aviso: a tabela '{tabela}' não pôde ser carregada no projeto.")
            continue
        aplicar_estilo(camada, **estilo)
        projeto.addMapLayer(camada, False)
        grupo.addLayer(camada)
        if tabela == "zona_interesse":
            zona = camada

    if zona is not None:
        try:
            canvas = iface.mapCanvas()
            tr = QgsCoordinateTransform(
                zona.crs(), canvas.mapSettings().destinationCrs(), projeto
            )
            extensao = tr.transformBoundingBox(zona.extent())
            extensao.scale(1.1)
            canvas.setExtent(extensao)
            canvas.refresh()
        except Exception:
            pass


# =============================================================================
# 9. FASE 1 - GERAÇÃO DA ZONA DE INTERESSE
# =============================================================================

class Progresso:
    """Barra de progresso com cancelamento, sem travar a interface."""

    def __init__(self, total, titulo):
        self.d = QProgressDialog("Preparando...", "Cancelar", 0, max(1, total), iface.mainWindow())
        self.d.setWindowTitle(titulo)
        self.d.setWindowModality(Qt.WindowModal)
        self.d.setMinimumDuration(0)
        self.n = 0

    def passo(self, texto=None):
        self.n += 1
        if texto and self.n % 25 == 1:
            self.d.setLabelText(texto)
        self.d.setValue(min(self.n, self.d.maximum()))
        if self.n % 25 == 0:
            QApplication.processEvents()
        if self.d.wasCanceled():
            raise InterruptedError("Operação cancelada pelo usuário.")

    def texto(self, texto):
        self.d.setLabelText(texto)
        QApplication.processEvents()

    def fechar(self):
        self.d.close()


def gerar_zona(cfg):
    """Executa a Fase 1 e retorna a pasta final do pacote."""
    camadas = cfg["camadas"]
    somente_sel = cfg["somente_selecionadas"]
    distancia = cfg["distancia"]

    # --- Cálculo em memória ---------------------------------------------------
    total = sum(
        c.selectedFeatureCount() if somente_sel else max(0, c.featureCount())
        for c in camadas
    )
    prog = Progresso(2 * total + 3, "Gerando zona de interesse")
    try:
        registros, vazias, extensao = ler_imoveis(camadas, somente_sel, prog)
        if not registros:
            raise Exception("As camadas marcadas não possuem geometrias de imóveis utilizáveis.")

        crs_calc, motivo_crs, avisos = escolher_crs(extensao, cfg["fuso"])
        validos, corrigidas, descartadas = preparar_geometrias(registros, crs_calc, prog)
        if not validos:
            raise Exception("Nenhum imóvel ficou válido após a preparação das geometrias.")

        prog.texto("Gerando envoltória, zona de interesse e faixas...")
        uniao, envoltoria, zi, faixas = construir_zona(
            [r["geometria_calc"] for r in validos], distancia, cfg["limites"]
        )
        prog.passo()

        prog.texto("Medindo áreas e perímetros (elipsoide GRS80)...")
        med = medidor(crs_calc)
        for r in validos:
            r["area_ha"], r["perimetro_m"] = medir(med, r["geometria_calc"])
        soma_imoveis_ha = sum(r["area_ha"] for r in validos)
        area_uniao_ha, _ = medir(med, uniao)
        sobreposicao_ha = max(soma_imoveis_ha - area_uniao_ha, 0.0)
        area_env_ha, per_env_m = medir(med, envoltoria)
        area_zi_ha, per_zi_m = medir(med, zi)
        for f in faixas:
            f["area_ha"], _ = medir(med, f["geometria"])
        prog.passo()
    finally:
        prog.fechar()

    if vazias:
        avisos.append(f"{vazias} feição(ões) de imóvel sem geometria foram ignoradas.")
    if corrigidas:
        avisos.append(f"{corrigidas} geometria(s) inválida(s) corrigida(s) somente na cópia.")
    if descartadas:
        avisos.append(
            f"{len(descartadas)} geometria(s) não puderam ser corrigidas e foram "
            f"descartadas: {', '.join(descartadas[:10])}"
            + (" ..." if len(descartadas) > 10 else "")
        )
    if sobreposicao_ha > 0.0001:
        avisos.append(
            f"Há {numero_br(sobreposicao_ha, 4)} ha de sobreposição entre imóveis "
            "(ex.: mesmo imóvel no CAR e no SIGEF). A união elimina a duplicidade."
        )

    # --- Confirmação antes de gravar -----------------------------------------
    texto_faixas = ", ".join(f["faixa"] for f in faixas) if faixas else "não geradas"
    resumo = (
        f"Imóveis utilizados: {len(validos)} de {len(registros) + vazias} lido(s)\n"
        f"CRS de cálculo e saída: {crs_calc.authid()} - {crs_calc.description()}\n"
        f"Critério do CRS: {motivo_crs}\n\n"
        f"Área dos imóveis (união): {numero_br(area_uniao_ha, 4)} ha\n"
        f"Envoltória (casca convexa): {numero_br(area_env_ha, 4)} ha\n"
        f"Zona de interesse ({numero_br(distancia, 0)} m): {numero_br(area_zi_ha, 4)} ha\n"
        f"Faixas: {texto_faixas}\n"
    )
    if avisos:
        resumo += "\nAvisos:\n" + "\n".join("• " + a for a in avisos) + "\n"
    resumo += "\nGravar o resultado?"

    if QMessageBox.question(
        iface.mainWindow(), "Confirmar zona de interesse", resumo,
        QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes
    ) != QMessageBox.Yes:
        raise InterruptedError("Gravação cancelada pelo usuário.")

    # --- Montagem do GeoPackage em pasta temporária --------------------------
    nome_pacote, pasta_final, pasta_temp = proxima_pasta(cfg["destino"], cfg["nome_base"])
    try:
        os.makedirs(os.path.join(pasta_temp, "dados"))
        os.makedirs(os.path.join(pasta_temp, "logs"))
        log = os.path.join(pasta_temp, "logs", LOG)
        gpkg = os.path.join(pasta_temp, "dados", GPKG_ZI)
        criado_em = agora()
        epsg = crs_calc.authid().split(":")[-1]

        logar(log, f"Início {FERRAMENTA} v{VERSAO}. Pacote {nome_pacote}.")
        logar(log, f"CRS {crs_calc.authid()} | {motivo_crs}")
        for a in avisos:
            logar(log, f"AVISO: {a}")

        camada_imoveis = preencher(
            camada_memoria("imoveis", "MultiPolygon", crs_calc, [
                ("id_imovel", T_INTEIRO), ("camada_origem", T_TEXTO), ("fid_origem", T_INT64),
                ("area_ha", T_REAL), ("perimetro_m", T_REAL),
                ("geometria_corrigida", T_TEXTO), ("atributos_origem", T_TEXTO)
            ]),
            [
                (r["geometria_calc"], [
                    i, r["camada"].name(), int(r["fid"]),
                    round(r["area_ha"], 4), round(r["perimetro_m"], 2),
                    "SIM" if r["corrigida"] else "NAO",
                    json.dumps(r["atributos"], ensure_ascii=False, default=str)
                ])
                for i, r in enumerate(validos, 1)
            ]
        )

        camada_env = preencher(
            camada_memoria("envoltoria", "MultiPolygon", crs_calc, [
                ("metodo", T_TEXTO), ("qtd_imoveis", T_INTEIRO), ("area_ha", T_REAL),
                ("perimetro_m", T_REAL), ("crs", T_TEXTO), ("criado_em", T_TEXTO)
            ]),
            [(envoltoria, [
                "CASCA_CONVEXA", len(validos), round(area_env_ha, 4),
                round(per_env_m, 2), crs_calc.authid(), criado_em
            ])]
        )

        camada_zi = preencher(
            camada_memoria("zona_interesse", "MultiPolygon", crs_calc, [
                ("distancia_m", T_REAL), ("metodo_envoltoria", T_TEXTO), ("area_ha", T_REAL),
                ("area_entorno_ha", T_REAL), ("perimetro_m", T_REAL),
                ("crs", T_TEXTO), ("criado_em", T_TEXTO)
            ]),
            [(zi, [
                distancia, "CASCA_CONVEXA", round(area_zi_ha, 4),
                round(area_zi_ha - area_env_ha, 4), round(per_zi_m, 2),
                crs_calc.authid(), criado_em
            ])]
        )

        saidas = [("imoveis", camada_imoveis), ("envoltoria", camada_env), ("zona_interesse", camada_zi)]

        if faixas:
            saidas.append(("zi_faixas", preencher(
                camada_memoria("zi_faixas", "MultiPolygon", crs_calc, [
                    ("ordem", T_INTEIRO), ("faixa", T_TEXTO), ("dist_min_m", T_REAL),
                    ("dist_max_m", T_REAL), ("area_ha", T_REAL)
                ]),
                [
                    (f["geometria"], [
                        f["ordem"], f["faixa"], f["dist_min_m"], f["dist_max_m"],
                        round(f["area_ha"], 4)
                    ])
                    for f in faixas
                ]
            )))

        metadados = [
            ("ferramenta", f"{FERRAMENTA} v{VERSAO}"),
            ("fase", "1 - Zona de interesse"),
            ("criado_em", criado_em),
            ("qgis", Qgis.QGIS_VERSION),
            ("pacote", nome_pacote),
            ("datum", "SIRGAS 2000"),
            ("crs_calculo_e_saida", f"{crs_calc.authid()} - {crs_calc.description()}"),
            ("criterio_crs", motivo_crs),
            ("metodo_envoltoria", "Casca convexa da união dos imóveis"),
            ("distancia_buffer_m", f"{distancia:.0f}"),
            ("segmentos_buffer_por_quarto_de_circulo", str(SEGMENTOS_BUFFER)),
            ("faixas", texto_faixas),
            ("referencia_das_faixas", "Distância medida a partir da borda da envoltória"),
            ("escopo_feicoes", "Somente selecionadas" if somente_sel else "Todas as feições"),
            ("metodo_medicao", f"Elipsoidal, {ELIPSOIDE} (QgsDistanceArea)"),
            ("imoveis_lidos", str(len(registros) + vazias)),
            ("imoveis_utilizados", str(len(validos))),
            ("geometrias_vazias_ignoradas", str(vazias)),
            ("geometrias_corrigidas_na_copia", str(corrigidas)),
            ("geometrias_descartadas", str(len(descartadas))),
            ("area_soma_imoveis_ha", f"{soma_imoveis_ha:.4f}"),
            ("area_uniao_imoveis_ha", f"{area_uniao_ha:.4f}"),
            ("sobreposicao_entre_imoveis_ha", f"{sobreposicao_ha:.4f}"),
            ("area_envoltoria_ha", f"{area_env_ha:.4f}"),
            ("area_zona_interesse_ha", f"{area_zi_ha:.4f}"),
            ("avisos", " | ".join(avisos) if avisos else "NENHUM"),
            ("limitacoes", LIMITACOES),
        ]
        for i, c in enumerate(camadas, 1):
            metadados.append((
                f"fonte_imoveis_{i:02d}",
                f"{c.name()} | {c.crs().authid()} | {c.publicSource()} | "
                f"filtro: {c.subsetString() or 'nenhum'} | fonte/escala/data-base: não informado"
            ))
            # Origem isolada: usada na Fase 2 para excluir os imóveis do catálogo
            metadados.append((f"origem_imoveis_{i:02d}", c.publicSource()))
        saidas.append(("metadados", preencher(
            camada_memoria("metadados", "None", None, [("chave", T_TEXTO), ("valor", T_TEXTO)]),
            [(None, [k, v]) for k, v in metadados]
        )))

        for i, (tabela, camada) in enumerate(saidas):
            gravar(camada, gpkg, tabela, i == 0)
            validar_tabela(gpkg, tabela, camada.featureCount(), None if tabela == "metadados" else epsg)
            logar(log, f"Tabela gravada e validada: {tabela} ({camada.featureCount()} registro(s))")

        del camada_imoveis, camada_env, camada_zi, saidas
        logar(log, "GeoPackage concluído.")
        publicar_pasta(pasta_temp, pasta_final)

    except PastaMantida:
        raise
    except Exception:
        if os.path.isdir(pasta_temp):
            try:
                shutil.rmtree(pasta_temp)
                print("Pasta temporária removida.")
            except Exception as erro_limpeza:
                print(f"Não foi possível remover a pasta temporária: {erro_limpeza}")
        raise

    if cfg["carregar"]:
        carregar_no_projeto(os.path.join(pasta_final, "dados", GPKG_ZI), nome_pacote, bool(faixas))

    print("\n" + "-" * 78)
    print("ZONA DE INTERESSE CONCLUÍDA")
    print(pasta_final)
    print(f"CRS: {crs_calc.authid()} | Imóveis: {len(validos)} | ZI: {numero_br(area_zi_ha, 4)} ha")
    print("-" * 78)
    QgsMessageLog.logMessage(f"Zona de interesse gerada: {pasta_final}", FERRAMENTA, Qgis.Success)
    return pasta_final


# =============================================================================
# 10. FASE 2 - LEITURA DO PACOTE E CATÁLOGO
# =============================================================================

def ler_pacote(pasta):
    """Lê ZI, imóveis e metadados de um pacote ZI_..._v00X."""
    pasta = os.path.normpath(pasta)
    gpkg = os.path.join(pasta, "dados", GPKG_ZI)
    if not os.path.isfile(gpkg):
        raise Exception(
            f"Arquivo não encontrado:\n{gpkg}\n\n"
            "Selecione a pasta do pacote (ZI_..._v00X), e não a subpasta 'dados'."
        )

    zl = QgsVectorLayer(f"{gpkg}|layername=zona_interesse", "zi", "ogr")
    il = QgsVectorLayer(f"{gpkg}|layername=imoveis", "imoveis", "ogr")
    ml = QgsVectorLayer(f"{gpkg}|layername=metadados", "metadados", "ogr")
    el = QgsVectorLayer(f"{gpkg}|layername=envoltoria", "envoltoria", "ogr")
    fl = QgsVectorLayer(f"{gpkg}|layername=zi_faixas", "faixas", "ogr")
    try:
        if not zl.isValid() or not il.isValid():
            raise Exception(
                "O GeoPackage não contém as tabelas 'zona_interesse' e 'imoveis'.\n\n"
                "Gere a zona de interesse novamente com este script."
            )
        crs = zl.crs()
        if not crs.isValid() or crs.isGeographic():
            raise Exception(
                f"A zona de interesse precisa estar em CRS projetado (UTM). "
                f"CRS encontrado: {crs.authid() or 'inválido'}."
            )
        feicoes_zi = list(zl.getFeatures())
        if len(feicoes_zi) != 1 or feicoes_zi[0].geometry().isEmpty():
            raise Exception("A tabela 'zona_interesse' deve ter exatamente 1 feição com geometria.")
        zi = QgsGeometry(feicoes_zi[0].geometry())
        idx = zl.fields().indexOf("distancia_m")
        distancia = feicoes_zi[0][idx] if idx >= 0 else None

        geoms = [
            QgsGeometry(f.geometry()) for f in il.getFeatures()
            if f.geometry() is not None and not f.geometry().isEmpty()
        ]
        if not geoms:
            raise Exception("A tabela 'imoveis' do pacote está vazia.")
        imoveis = geoms[0] if len(geoms) == 1 else QgsGeometry.unaryUnion(geoms)
        if imoveis is None or imoveis.isEmpty():
            raise Exception("Falha ao unir os imóveis do pacote.")

        envoltoria = None
        if el.isValid():
            for f in el.getFeatures():
                envoltoria = QgsGeometry(f.geometry())
                break
        if envoltoria is None or envoltoria.isEmpty():
            envoltoria = imoveis.convexHull()

        faixas = []
        if fl.isValid():
            for f in fl.getFeatures():
                try:
                    faixas.append({
                        "faixa": str(f["faixa"]),
                        "min": float(f["dist_min_m"]),
                        "max": float(f["dist_max_m"]),
                    })
                except (TypeError, ValueError, KeyError):
                    pass
            faixas.sort(key=lambda x: x["min"])

        metadados = {}
        if ml.isValid():
            for f in ml.getFeatures():
                metadados[str(f["chave"])] = str(f["valor"])
    finally:
        del zl, il, ml, el, fl
        gc.collect()

    # Origens dos imóveis: chave nova (v0.2.0) ou leitura da chave antiga (v0.1.0)
    origens = set()
    for chave, valor in metadados.items():
        if chave.startswith("origem_imoveis_"):
            origens.add(chave_origem(valor))
        elif chave.startswith("fonte_imoveis_"):
            partes = valor.split(" | ")
            if len(partes) >= 3:
                origens.add(chave_origem(partes[2]))

    try:
        distancia = float(distancia)
    except (TypeError, ValueError):
        distancia = None

    return {
        "pasta": pasta,
        "nome": os.path.basename(pasta),
        "gpkg": gpkg,
        "crs": crs,
        "zi": zi,
        "imoveis": imoveis,
        "envoltoria": envoltoria,
        "faixas": faixas,
        "n_imoveis": len(geoms),
        "distancia": distancia,
        "origens_imoveis": origens,
        "metadados": metadados,
    }


def tokens(texto):
    return [t for t in re.split(r"[^a-z0-9]+", sem_acentos(texto).lower()) if t]


def coincide(t, p):
    """Palavra inteira; prefixo só para palavras-chave com 5 letras ou mais."""
    return t == p or (len(p) >= 5 and t.startswith(p))


def tema_por_texto(texto):
    """
    Sugere o tema de um texto (nome de grupo ou camada).
    1) Código explícito no início: '02_areas...', '03 Hidrografia'.
    2) Palavras-chave: vence o tema com mais coincidências; empate fica com
       o tema de menor código.
    """
    tk = tokens(texto)
    if not tk:
        return None
    if tk[0] in CODIGO_TEMA:
        return CODIGO_TEMA[tk[0]]
    # Código Florestal (Lei 12.651/2012) - nunca no tema 02 (SNUC)
    if any(t in ("app", "apps") for t in tk):
        hidrica = any(coincide(t, p) for t in tk for p in PALAVRAS_APP_HIDRICA)
        if hidrica and APP_HIDRICA_NO_TEMA_03:
            return "03_recursos_hidricos"
        return TEMA_CODIGO_FLORESTAL
    if ("reserva" in tk and "legal" in tk) or ("uso" in tk and "restrito" in tk):
        return TEMA_CODIGO_FLORESTAL
    # Territórios tradicionais prevalecem sobre o órgão (ex.: quilombolas do INCRA)
    if any(coincide(t, p) for t in tk for p in ("quilomb", "indigen")):
        return "02_areas_protegidas"
    melhor, pontos = None, 0
    for tema, palavras in PALAVRAS_CHAVE.items():
        n = sum(
            1 for t in tk
            if any(coincide(t, p) for p in palavras)
        )
        if n > pontos:
            melhor, pontos = tema, n
    return melhor


def sugerir_tema(camada, raiz):
    """Ordem: grupos do painel (do mais próximo ao mais externo), nome, arquivo."""
    no = raiz.findLayer(camada.id())
    pai = no.parent() if no is not None else None
    while pai is not None and pai.parent() is not None:
        tema = tema_por_texto(pai.name())
        if tema:
            return tema, f"grupo '{pai.name()}'"
        pai = pai.parent()
    tema = tema_por_texto(camada.name())
    if tema:
        return tema, "nome da camada"
    arquivo = os.path.splitext(os.path.basename(caminho_da_fonte(camada.publicSource())))[0]
    tema = tema_por_texto(arquivo)
    if tema:
        return tema, "nome do arquivo"
    return TEMA_OUTROS, "nenhuma regra reconhecida - revisar"


def motivo_bloqueio(camada):
    if not camada.isValid():
        return "camada inválida (fonte indisponível)"
    origem = camada.publicSource().lower()
    if (
        camada.providerType().lower() in PROVEDORES_WEB
        or origem.startswith(("http:", "https:", "/vsicurl"))
        or "url=" in origem
    ):
        return "serviço web (fora da v1)"
    if not camada.crs().isValid():
        return "CRS não definido"
    if camada.isEditable():
        return "camada em edição - salve ou descarte as edições"
    return None


def nome_unico(nome, usados):
    candidato, n = nome, 2
    while candidato in usados:
        candidato = f"{nome[:46]}_{n}"
        n += 1
    usados.add(candidato)
    return candidato


def montar_catalogo(pacote, ids_imoveis):
    """Lista as camadas vetoriais candidatas, com tema, modo e nome sugeridos."""
    raiz = QgsProject.instance().layerTreeRoot()
    itens = []
    for c in QgsProject.instance().mapLayers().values():
        if c.type() != TIPO_VETOR or not c.isSpatial():
            continue
        origem = c.publicSource()
        if (
            c.id() in ids_imoveis
            or chave_origem(origem) in pacote["origens_imoveis"]
            or dentro_da_pasta(origem, pacote["pasta"])
        ):
            continue
        tema, regra = sugerir_tema(c, raiz)
        itens.append({
            "camada": c,
            "bloqueio": motivo_bloqueio(c),
            "tema": tema,
            "regra": regra,
            "modo": MODO_PADRAO[tema],
        })

    itens.sort(key=lambda i: (i["bloqueio"] is not None, i["tema"], i["camada"].name().lower()))

    # A mesma origem com o mesmo filtro carregada mais de uma vez: só a primeira fica marcada
    vistos = {}
    for i in itens:
        i["duplicada_de"] = None
        if i["bloqueio"] is not None:
            continue
        chave = (chave_origem(i["camada"].publicSource()), i["camada"].subsetString())
        if chave in vistos:
            i["duplicada_de"] = vistos[chave]
        else:
            vistos[chave] = i["camada"].name()

    usados = {}
    for i in itens:
        i["nome_saida"] = nome_unico(
            normalizar(i["camada"].name(), False, 50), usados.setdefault(i["tema"], set())
        )
    return itens


# =============================================================================
# 11. FASE 2 - MOTOR DO DIAGNÓSTICO (NÃO GRAVA NAS CAMADAS)
# =============================================================================

class Alvos:
    """
    Guarda a ZI e a união dos imóveis densificadas e as entrega no CRS de
    cada camada (transformar a ZI, e não a camada, permite usar o índice
    espacial da fonte). Cada CRS é transformado uma única vez.
    """

    def __init__(self, pacote):
        self.crs = pacote["crs"]
        self.zi = pacote["zi"].densifyByDistance(DENSIFICAR_M)
        self.imoveis = pacote["imoveis"].densifyByDistance(DENSIFICAR_M)
        self.cache = {}

    def para(self, crs):
        chave = crs.authid() or crs.toWkt()
        if chave not in self.cache:
            zi, im = QgsGeometry(self.zi), QgsGeometry(self.imoveis)
            if crs != self.crs:
                tr = QgsCoordinateTransform(self.crs, crs, QgsProject.instance().transformContext())
                for g in (zi, im):
                    try:
                        ok = g.transform(tr)
                    except Exception:
                        ok = None
                    if ok != Qgis.GeometryOperationResult.Success:
                        raise Exception(
                            f"Falha ao transformar a ZI de {self.crs.authid()} "
                            f"para {crs.authid() or 'CRS personalizado'}."
                        )
            self.cache[chave] = (zi, im)
        return self.cache[chave]


def indice_espacial(camada):
    """SIM, NAO ou DESCONHECIDO (PostGIS costuma responder DESCONHECIDO)."""
    try:
        p = camada.hasSpatialIndex()
    except Exception:
        return "DESCONHECIDO"
    enum_novo = getattr(Qgis, "SpatialIndexPresence", None)
    presentes = [
        getattr(enum_novo, "Present", None),
        getattr(QgsFeatureSource, "SpatialIndexPresent", None),
    ]
    ausentes = [
        getattr(enum_novo, "NotPresent", None),
        getattr(QgsFeatureSource, "SpatialIndexNotPresent", None),
    ]
    if any(x is not None and p == x for x in presentes):
        return "SIM"
    if any(x is not None and p == x for x in ausentes):
        return "NAO"
    return "DESCONHECIDO"


def diagnosticar_camada(camada, alvos, aviso_progresso):
    """
    Conta as feições da camada que intersectam a ZI e, entre elas, as que
    intersectam os imóveis. Somente leitura.
    aviso_progresso(lidas) é chamado periodicamente e pode lançar
    InterruptedError para cancelar.
    """
    inicio = time.perf_counter()
    r = {
        "total": camada.featureCount(), "na_zi": 0, "imovel": 0, "entorno": 0,
        "vazias": 0, "invalidas": 0, "erros": 0,
        "indice": indice_espacial(camada), "resultado": "", "obs": [], "tempo_s": 0.0,
    }
    try:
        zi, im = alvos.para(camada.crs())
        motor_zi = QgsGeometry.createGeometryEngine(zi.constGet())
        motor_zi.prepareGeometry()
        motor_im = QgsGeometry.createGeometryEngine(im.constGet())
        motor_im.prepareGeometry()

        # Filtro por retângulo: usa o índice espacial da fonte quando existe.
        # O filtro (subset string) da camada é respeitado automaticamente.
        req = QgsFeatureRequest().setFilterRect(zi.boundingBox())
        req.setSubsetOfAttributes([])

        lidas = 0
        for f in camada.getFeatures(req):
            lidas += 1
            if lidas % 500 == 0:
                aviso_progresso(lidas)
            g = f.geometry()
            if g is None or g.isNull() or g.isEmpty():
                r["vazias"] += 1
                continue
            try:
                alvo = g
                dentro = motor_zi.intersects(alvo.constGet())
                if not dentro and not g.isGeosValid():
                    # Geometria inválida: testa de novo com cópia corrigida
                    corrigida = g.makeValid()
                    r["invalidas"] += 1
                    if corrigida is not None and not corrigida.isEmpty():
                        alvo = corrigida
                        dentro = motor_zi.intersects(alvo.constGet())
                if not dentro:
                    continue
                r["na_zi"] += 1
                if motor_im.intersects(alvo.constGet()):
                    r["imovel"] += 1
            except InterruptedError:
                raise
            except Exception:
                r["erros"] += 1

        r["entorno"] = r["na_zi"] - r["imovel"]
        if r["imovel"]:
            r["resultado"] = "INTERSECTA_IMOVEL"
        elif r["na_zi"]:
            r["resultado"] = "SOMENTE_ENTORNO"
        else:
            r["resultado"] = "SEM_OCORRENCIA"

        if r["indice"] == "NAO":
            r["obs"].append("sem índice espacial: leitura completa da camada")
        if r["invalidas"]:
            r["obs"].append(f"{r['invalidas']} geometria(s) inválida(s) testada(s) com cópia corrigida")
        if r["erros"]:
            r["obs"].append(f"{r['erros']} feição(ões) não puderam ser avaliadas")
    except InterruptedError:
        raise
    except Exception as e:
        r["resultado"] = "ERRO"
        r["obs"].append(str(e))

    if camada.subsetString():
        r["obs"].append(f"filtro ativo: {camada.subsetString()}")
    if camada.vectorJoins():
        r["obs"].append("join ativo na camada")
    r["tempo_s"] = time.perf_counter() - inicio
    return r


def gravar_csv_diagnostico(pacote, linhas):
    """Grava o CSV (separador ';', UTF-8 com BOM para abrir direto no Excel)."""
    caminho = proximo_arquivo(pacote["pasta"], "diagnostico_zi", ".csv")
    data = agora()
    dist = f"{pacote['distancia']:.0f}" if pacote["distancia"] else "não informado"
    with open(caminho, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(CAMPOS_CSV)
        for item, r in linhas:
            c = item["camada"]
            w.writerow([
                pacote["nome"], data, pacote["crs"].authid(), dist, c.name(),
                TEMAS.get(item["tema"], item["tema"]), MODOS.get(item["modo"], item["modo"]),
                item["nome_saida"], tipo_geometria(c),
                c.crs().authid() if c.crs().isValid() else "não definido",
                c.providerType(), c.publicSource(), c.subsetString() or "nenhum",
                r.get("total", ""), r.get("na_zi", ""), r.get("imovel", ""),
                r.get("entorno", ""), r["resultado"], r.get("indice", ""),
                r.get("invalidas", ""), r.get("vazias", ""), r.get("erros", ""),
                f"{r.get('tempo_s', 0):.2f}".replace(".", ","),
                item["fonte"] or "não informado", item["escala"] or "não informado",
                item["data_base"] or "não informado", " | ".join(r["obs"]),
            ])
    return caminho


# =============================================================================
# 11-A. FASE 3 - MOTOR DE RECORTE/EXTRAÇÃO E GPKGS TEMÁTICOS
# =============================================================================

# Nomes que colidem com colunas internas do GeoPackage
NOMES_RESERVADOS = {"fid", "geom", "geometry", "ogc_fid"}

# Tipos de campo aceitos diretamente (códigos QVariant/QMetaType):
# Bool, Int, LongLong, Double, String, ByteArray, Date, Time, DateTime.
# Os demais (listas, mapas, arrays do PostGIS etc.) são gravados como texto.
TIPOS_SUPORTADOS = {1, 2, 4, 6, 10, 12, 14, 15, 16}

URI_GEOMETRIA = {"Ponto": "MultiPoint", "Linha": "MultiLineString", "Polígono": "MultiPolygon"}

CAMPOS_RESUMO = [
    ("tema", T_TEXTO), ("tema_rotulo", T_TEXTO), ("nome_saida", T_TEXTO),
    ("arquivo", T_TEXTO), ("camada_origem", T_TEXTO), ("origem", T_TEXTO),
    ("provedor", T_TEXTO), ("filtro", T_TEXTO), ("crs_origem", T_TEXTO),
    ("geometria", T_TEXTO), ("modo", T_TEXTO), ("resultado", T_TEXTO),
    ("feicoes_saida", T_INTEIRO), ("feicoes_intersecta_imovel", T_INTEIRO),
    ("soma_area_na_zi_ha", T_REAL), ("soma_comp_na_zi_m", T_REAL),
    ("geometrias_corrigidas", T_INTEIRO), ("feicoes_descartadas", T_INTEIRO),
    ("erros", T_INTEIRO), ("campos_renomeados", T_TEXTO), ("fonte", T_TEXTO),
    ("escala", T_TEXTO), ("data_base", T_TEXTO), ("gerado_em", T_TEXTO),
    ("observacoes", T_TEXTO),
]


def motor_preparado(g):
    """Motor GEOS preparado. A geometria g precisa continuar existindo."""
    m = QgsGeometry.createGeometryEngine(g.constGet())
    m.prepareGeometry()
    return m


def ajustar_tipo(g, tipo_alvo):
    """Mantém só as partes do tipo da camada (ex.: descarta pontos de um recorte de linha)."""
    if g is None or g.isNull() or g.isEmpty():
        return None
    if QgsWkbTypes.geometryType(g.wkbType()) != tipo_alvo:
        g = g.convertToType(tipo_alvo, True)
        if g is None or g.isNull() or g.isEmpty():
            return None
    return g


def campos_zi(tipo):
    campos = [("zi_relacao", T_TEXTO), ("zi_dist_imovel_m", T_REAL), ("zi_faixa", T_TEXTO)]
    if tipo == "Polígono":
        campos += [("zi_area_ha", T_REAL), ("zi_area_orig_ha", T_REAL), ("zi_pct_na_zi", T_REAL)]
    elif tipo == "Linha":
        campos += [("zi_comp_m", T_REAL), ("zi_comp_orig_m", T_REAL), ("zi_pct_na_zi", T_REAL)]
    campos += [
        ("zi_modo", T_TEXTO), ("zi_camada_origem", T_TEXTO),
        ("zi_fid_origem", T_INT64), ("zi_geom_corrigida", T_TEXTO),
    ]
    return campos


def codigo_tipo(campo):
    t = campo.type()
    try:
        return int(t)
    except TypeError:
        return getattr(t, "value", -1)


def texto_de(valor):
    if not isinstance(valor, (list, dict)):
        valor = valor_json(valor)
    if valor is None:
        return None
    return valor if isinstance(valor, str) else json.dumps(valor, ensure_ascii=False, default=str)


def preparar_campos(camada, nomes_zi):
    """
    Copia os campos da origem evitando colisões com os campos zi_ e com
    nomes reservados do GPKG (comparação sem diferenciar maiúsculas).
    Retorna (campos, índices gravados como texto, lista de renomeações).
    """
    usados = {n.lower() for n in nomes_zi} | NOMES_RESERVADOS
    campos, como_texto, renomeados = [], set(), []
    for i, f in enumerate(camada.fields()):
        nome = f.name()
        novo = nome if nome.lower() not in usados else f"{nome}_orig"
        n = 2
        base = novo
        while novo.lower() in usados:
            novo = f"{base}_{n}"
            n += 1
        usados.add(novo.lower())
        if novo != nome:
            renomeados.append(f"{nome}->{novo}")
        if codigo_tipo(f) in TIPOS_SUPORTADOS:
            campo = QgsField(f)
            campo.setName(novo)
        else:
            campo = QgsField(novo, T_TEXTO)
            como_texto.add(i)
        campos.append(campo)
    return campos, como_texto, renomeados


def rotulo_faixa(envoltoria, g, faixas):
    """Faixa da parte da feição mais próxima da envoltória (mesma referência da Fase 1)."""
    if not faixas:
        return None
    d = envoltoria.distance(g)
    if d <= 0:
        return "ENVOLTORIA"
    for fx in faixas:
        if fx["min"] < d <= fx["max"] + 0.01:
            return fx["faixa"]
    return f"> {faixas[-1]['max']:.0f} m"


def percentual(parte, todo):
    return round(100.0 * parte / todo, 2) if todo > 0 else None


def extrair_camada(camada, modo, pacote, alvos, med, aviso_progresso):
    """
    Lê a camada (somente leitura), seleciona as feições que tocam a ZI,
    reprojeta para o UTM da ZI, corrige geometrias na cópia, recorta
    (RECORTAR) ou mantém inteiras (EXTRAIR) e calcula os campos zi_.
    Tudo fica em memória; a gravação acontece depois, para que o
    cancelamento não deixe tabelas pela metade.
    """
    tipo = tipo_geometria(camada)
    if tipo not in URI_GEOMETRIA:
        raise Exception("Tipo de geometria não suportado.")
    tipo_alvo = QgsWkbTypes.geometryType(camada.wkbType())
    crs_saida = pacote["crs"]

    # Teste rápido no CRS da camada (ZI densificada) + recorte exato em UTM
    zi_l, _ = alvos.para(camada.crs())
    motor_teste = motor_preparado(zi_l)
    zi_u, im_u, env_u = pacote["zi"], pacote["imoveis"], pacote["envoltoria"]
    motor_im = motor_preparado(im_u)
    tr = None
    if camada.crs() != crs_saida:
        tr = QgsCoordinateTransform(camada.crs(), crs_saida, QgsProject.instance().transformContext())

    extras = campos_zi(tipo)
    campos, como_texto, renomeados = preparar_campos(camada, [n for n, _ in extras])
    campos += [QgsField(n, t) for n, t in extras]

    est = dict(lidas=0, saida=0, imovel=0, corrigidas=0, descartadas=0, erros=0, vazias=0, medida=0.0)
    linhas = []
    req = QgsFeatureRequest().setFilterRect(zi_l.boundingBox())

    for f in camada.getFeatures(req):
        est["lidas"] += 1
        if est["lidas"] % 200 == 0:
            aviso_progresso(est["lidas"])
        g0 = f.geometry()
        if g0 is None or g0.isNull() or g0.isEmpty():
            est["vazias"] += 1
            continue
        try:
            dentro = motor_teste.intersects(g0.constGet())
            if not dentro and not g0.isGeosValid():
                gv = g0.makeValid()
                dentro = gv is not None and not gv.isEmpty() and motor_teste.intersects(gv.constGet())
            if not dentro:
                continue

            # Cópia reprojetada, 2D, corrigida se necessário
            g = QgsGeometry(g0)
            if tr is not None and g.transform(tr) != Qgis.GeometryOperationResult.Success:
                raise Exception("falha na reprojeção")
            g.get().dropZValue()
            g.get().dropMValue()
            corrigida = False
            if not g.isGeosValid():
                g = ajustar_tipo(g.makeValid(), tipo_alvo)
                corrigida = True
                if g is None:
                    est["descartadas"] += 1
                    continue

            # Parte dentro da ZI (exata, em UTM)
            parte = ajustar_tipo(g.intersection(zi_u), tipo_alvo)
            if parte is None:
                # tocava a ZI apenas na borda (ou só no teste densificado)
                est["descartadas"] += 1
                continue
            saida = QgsGeometry(parte) if modo == "RECORTAR" else QgsGeometry(g)
            saida.convertToMultiType()

            # Enriquecimento
            toca = motor_im.intersects(saida.constGet())
            valores = [
                "INTERSECTA_IMOVEL" if toca else "ENTORNO",
                0.0 if toca else round(im_u.distance(saida), 2),
                rotulo_faixa(env_u, saida, pacote["faixas"]),
            ]
            if tipo == "Polígono":
                v_zi = abs(med.measureArea(parte)) / 10000.0
                v_tot = abs(med.measureArea(g)) / 10000.0
                valores += [round(v_zi, 4), round(v_tot, 4), percentual(v_zi, v_tot)]
                est["medida"] += v_zi
            elif tipo == "Linha":
                v_zi = abs(med.measureLength(parte))
                v_tot = abs(med.measureLength(g))
                valores += [round(v_zi, 2), round(v_tot, 2), percentual(v_zi, v_tot)]
                est["medida"] += v_zi
            valores += [modo, camada.name(), int(f.id()), "SIM" if corrigida else "NAO"]

            atributos = list(f.attributes())
            for i in como_texto:
                atributos[i] = texto_de(atributos[i])
            linhas.append((saida, atributos + valores))
            est["saida"] += 1
            est["imovel"] += int(toca)
            est["corrigidas"] += int(corrigida)
        except InterruptedError:
            raise
        except Exception:
            est["erros"] += 1

    obs = []
    if est["corrigidas"]:
        obs.append(f"{est['corrigidas']} geometria(s) corrigida(s) somente na cópia")
    if est["descartadas"]:
        obs.append(f"{est['descartadas']} feição(ões) tocavam a ZI só na borda ou ficaram vazias (descartadas)")
    if est["erros"]:
        obs.append(f"{est['erros']} feição(ões) não puderam ser processadas")
    if est["vazias"]:
        obs.append(f"{est['vazias']} feição(ões) sem geometria ignoradas")
    if renomeados:
        obs.append("campos renomeados: " + ", ".join(renomeados))
    if como_texto:
        obs.append(f"{len(como_texto)} campo(s) de lista/mapa gravado(s) como texto")
    if camada.subsetString():
        obs.append(f"filtro ativo: {camada.subsetString()}")
    if indice_espacial(camada) == "NAO":
        obs.append("sem índice espacial: leitura completa da camada")
    return dict(tipo=tipo, campos=campos, linhas=linhas, est=est, renomeados=renomeados, obs=obs)


def resultado_extracao(res):
    if res.get("erro"):
        return "ERRO"
    if not res["linhas"]:
        return "SEM_OCORRENCIA"
    return "INTERSECTA_IMOVEL" if res["est"]["imovel"] else "SOMENTE_ENTORNO"


def tabelas_gpkg(gpkg):
    """Nomes (minúsculos) das tabelas de um GPKG; vazio se o arquivo não existe."""
    if not os.path.isfile(gpkg):
        return set()
    ds = ogr.Open(gpkg, 0)
    if ds is None:
        raise Exception(f"Não foi possível abrir {gpkg}.")
    try:
        return {ds.GetLayerByIndex(i).GetName().lower() for i in range(ds.GetLayerCount())}
    finally:
        ds = None


def tabelas_carregadas(pasta_dados):
    """(arquivo, tabela) das camadas do projeto que vêm de dados/ do pacote."""
    saida = set()
    for c in QgsProject.instance().mapLayers().values():
        src = c.source()
        caminho = caminho_da_fonte(src)
        if not dentro_da_pasta(caminho, pasta_dados):
            continue
        m = re.search(r"layername=([^|]+)", src)
        nome = m.group(1).strip().lower() if m else "*"
        saida.add((os.path.normcase(os.path.normpath(caminho)), nome))
    return saida


def remover_tabela(gpkg, nome):
    """Remove uma tabela gerada anteriormente por este script (com confirmação prévia)."""
    ds = ogr.Open(gpkg, 1)
    if ds is None:
        raise Exception(f"Não foi possível abrir {gpkg} para atualização.")
    try:
        for i in range(ds.GetLayerCount()):
            if ds.GetLayerByIndex(i).GetName().lower() == nome.lower():
                if ds.DeleteLayer(i) != 0:
                    raise Exception(f"Não foi possível remover a tabela antiga '{nome}'.")
                break
    finally:
        ds = None


def gravar_tabela_tematica(pacote, gpkg, nome, res):
    crs = pacote["crs"]
    camada = QgsVectorLayer(f"{URI_GEOMETRIA[res['tipo']]}?crs={crs.authid()}", nome, "memory")
    if not camada.isValid():
        raise Exception(f"Falha ao criar a camada temporária '{nome}'.")
    if not camada.dataProvider().addAttributes(res["campos"]):
        raise Exception(f"Falha ao criar os campos de '{nome}' (tipo de campo não aceito).")
    camada.updateFields()
    preencher(camada, res["linhas"])
    if camada.featureCount() != len(res["linhas"]):
        raise Exception(f"'{nome}': {camada.featureCount()} de {len(res['linhas'])} feições na camada temporária.")
    gravar(camada, gpkg, nome, not os.path.exists(gpkg))
    validar_tabela(gpkg, nome, len(res["linhas"]), crs.authid().split(":")[-1])
    del camada


def gravar_resumo_tematico(pacote, resultados):
    """
    Atualiza a tabela resumo_tematico do 00_zona_interesse.gpkg.
    Linhas de execuções anteriores são mantidas; as camadas processadas
    agora substituem as linhas de mesmo tema e nome de saída.
    """
    gpkg = pacote["gpkg"]
    nomes = [n for n, _ in CAMPOS_RESUMO]
    linhas = {}
    antigo = QgsVectorLayer(f"{gpkg}|layername=resumo_tematico", "resumo", "ogr")
    if antigo.isValid():
        idx = {n: antigo.fields().indexOf(n) for n in nomes}
        for f in antigo.getFeatures():
            reg = [valor_json(f[idx[n]]) if idx[n] >= 0 else None for n in nomes]
            linhas[(str(reg[0]), str(reg[2]))] = reg
    del antigo
    gc.collect()

    data = agora()
    for x, res in resultados:
        c = x["camada"]
        est = res.get("est") or {}
        tipo = tipo_geometria(c)
        obs = res.get("erro") or " | ".join(res.get("obs", []))
        linhas[(x["tema"], x["nome_saida"])] = [
            x["tema"], TEMAS[x["tema"]], x["nome_saida"],
            f"{x['tema']}.gpkg" if res.get("linhas") else "",
            c.name(), c.publicSource(), c.providerType(), c.subsetString() or "nenhum",
            c.crs().authid(), tipo, MODOS[x["modo"]], resultado_extracao(res),
            est.get("saida", 0), est.get("imovel", 0),
            round(est["medida"], 4) if est and tipo == "Polígono" else None,
            round(est["medida"], 2) if est and tipo == "Linha" else None,
            est.get("corrigidas", 0), est.get("descartadas", 0), est.get("erros", 0),
            ", ".join(res.get("renomeados", [])),
            x["fonte"] or "não informado", x["escala"] or "não informado",
            x["data_base"] or "não informado", data, obs,
        ]

    mem = camada_memoria("resumo_tematico", "None", None, CAMPOS_RESUMO)
    preencher(mem, [(None, linhas[k]) for k in sorted(linhas)])
    gravar(mem, gpkg, "resumo_tematico", False)
    validar_tabela(gpkg, "resumo_tematico", len(linhas), None)
    del mem


def carregar_base(pacote, gravadas):
    """Carrega as tabelas gravadas agora, em subgrupos por tema."""
    projeto = QgsProject.instance()
    grupo = projeto.layerTreeRoot().insertGroup(0, f"{pacote['nome']} - base temática")
    subgrupos = {}
    for tema, nome, gpkg in sorted(gravadas):
        if tema not in subgrupos:
            subgrupos[tema] = grupo.addGroup(TEMAS[tema])
        camada = QgsVectorLayer(f"{gpkg}|layername={nome}", nome, "ogr")
        if not camada.isValid():
            print(f"Aviso: '{nome}' não pôde ser carregada no projeto.")
            continue
        projeto.addMapLayer(camada, False)
        subgrupos[tema].addLayer(camada)


# =============================================================================
# 12. INTERFACE - JANELA INICIAL (FASE 1)
# =============================================================================

class JanelaZI(QDialog):
    def __init__(self, candidatas, parent=None):
        super().__init__(parent)
        self.candidatas = {c.id(): c for c in candidatas}
        self.setWindowTitle(f"{FERRAMENTA} v{VERSAO}")
        self.setMinimumWidth(720)
        self.setWindowModality(Qt.ApplicationModal)
        L = QVBoxLayout(self)

        intro = QLabel(
            "<b>Zona de interesse.</b> Gere uma nova ZI a partir dos imóveis ou "
            "reutilize um pacote já gerado. Em seguida, abre o catálogo de camadas "
            "para o diagnóstico. As camadas originais não são alteradas."
        )
        intro.setWordWrap(True)
        L.addWidget(intro)

        # --- 0. Origem da ZI -------------------------------------------------
        g0 = QGroupBox("0. Zona de interesse")
        l0 = QVBoxLayout(g0)
        self.rb_nova = QRadioButton("Gerar nova zona de interesse a partir dos imóveis")
        self.rb_exist = QRadioButton("Usar zona de interesse existente (pasta ZI_..._v00X)")
        h0 = QHBoxLayout()
        self.pasta_zi = QLineEdit()
        self.pasta_zi.setReadOnly(True)
        self.bt_zi = QPushButton("Selecionar...")
        self.bt_zi.clicked.connect(self.escolher_zi)
        h0.addWidget(self.pasta_zi)
        h0.addWidget(self.bt_zi)
        l0.addWidget(self.rb_nova)
        l0.addWidget(self.rb_exist)
        l0.addLayout(h0)
        L.addWidget(g0)

        # --- 1. Imóveis ------------------------------------------------------
        self.gi = QGroupBox("1. Camadas de imóveis")
        li = QVBoxLayout(self.gi)
        self.lista = QListWidget()
        selecionadas = {c.id() for c in iface.layerTreeView().selectedLayers()}
        for c in candidatas:
            crs = c.crs().authid() if c.crs().isValid() else "CRS inválido"
            item = QListWidgetItem(
                f"{c.name()}  |  {crs}  |  {c.featureCount()} feição(ões), "
                f"{c.selectedFeatureCount()} selecionada(s)"
            )
            item.setData(Qt.UserRole, c.id())
            item.setToolTip(c.publicSource())
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked if c.id() in selecionadas else Qt.Unchecked)
            self.lista.addItem(item)
        li.addWidget(self.lista)
        self.rb_todas = QRadioButton("Usar todas as feições das camadas marcadas")
        self.rb_sel = QRadioButton("Usar somente as feições selecionadas")
        self.rb_todas.setChecked(True)
        li.addWidget(self.rb_todas)
        li.addWidget(self.rb_sel)
        L.addWidget(self.gi)

        # --- 2. Zona de interesse --------------------------------------------
        self.gz = QGroupBox("2. Parâmetros da zona de interesse")
        fz = QFormLayout(self.gz)
        self.distancia = QDoubleSpinBox()
        self.distancia.setRange(1, 50000)
        self.distancia.setDecimals(0)
        self.distancia.setSingleStep(100)
        self.distancia.setValue(DISTANCIA_PADRAO_M)
        self.distancia.setSuffix(" m")
        self.chk_faixas = QCheckBox("Gerar faixas de distância")
        self.chk_faixas.setChecked(True)
        self.faixas = QLineEdit(FAIXAS_PADRAO)
        self.faixas.setPlaceholderText("Limites intermediários, separados por ponto e vírgula")
        self.chk_faixas.toggled.connect(self.faixas.setEnabled)
        self.fuso = QComboBox()
        self.fuso.addItem("Automático pelo centro dos imóveis (recomendado)", None)
        for z in FUSOS_SUL:
            self.fuso.addItem(f"SIRGAS 2000 / UTM {z}S (EPSG:{31960 + z})", (z, "S"))
        for z in FUSOS_NORTE:
            self.fuso.addItem(f"SIRGAS 2000 / UTM {z}N (EPSG:{31954 + z})", (z, "N"))
        fz.addRow("Distância do buffer:", self.distancia)
        fz.addRow("", self.chk_faixas)
        fz.addRow("Limites intermediários (m):", self.faixas)
        fz.addRow("Fuso UTM:", self.fuso)
        L.addWidget(self.gz)

        # --- 3. Saída --------------------------------------------------------
        self.gs = QGroupBox("3. Saída")
        fs = QFormLayout(self.gs)
        self.nome = QLineEdit(nome_projeto())
        h = QHBoxLayout()
        self.destino = QLineEdit()
        self.destino.setReadOnly(True)
        b = QPushButton("Selecionar...")
        b.clicked.connect(self.escolher)
        h.addWidget(self.destino)
        h.addWidget(b)
        self.chk_carregar = QCheckBox("Carregar o resultado no projeto")
        self.chk_carregar.setChecked(True)
        fs.addRow("Nome-base:", self.nome)
        fs.addRow("Pasta de destino:", h)
        fs.addRow("", self.chk_carregar)
        L.addWidget(self.gs)

        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.button(QDialogButtonBox.Ok).setText("Continuar")
        bb.button(QDialogButtonBox.Cancel).setText("Cancelar")
        bb.accepted.connect(self.checar)
        bb.rejected.connect(self.reject)
        L.addWidget(bb)

        self.rb_nova.toggled.connect(self.alternar)
        if candidatas:
            self.rb_nova.setChecked(True)
        else:
            self.rb_nova.setEnabled(False)
            self.rb_nova.setText(self.rb_nova.text() + " (nenhuma camada poligonal no projeto)")
            self.rb_exist.setChecked(True)
        self.alternar()

    def alternar(self, *_):
        nova = self.rb_nova.isChecked()
        for w in (self.gi, self.gz, self.gs):
            w.setEnabled(nova)
        self.pasta_zi.setEnabled(not nova)
        self.bt_zi.setEnabled(not nova)

    def escolher(self):
        p = QFileDialog.getExistingDirectory(self, "Selecionar pasta de destino", os.path.expanduser("~"))
        if p:
            self.destino.setText(os.path.normpath(p))

    def escolher_zi(self):
        p = QFileDialog.getExistingDirectory(
            self, "Selecionar pasta do pacote (ZI_..._v00X)", os.path.expanduser("~")
        )
        if p:
            self.pasta_zi.setText(os.path.normpath(p))

    def camadas_marcadas(self):
        return [
            self.candidatas[self.lista.item(i).data(Qt.UserRole)]
            for i in range(self.lista.count())
            if self.lista.item(i).checkState() == Qt.Checked
        ]

    def limites_faixas(self):
        if not self.chk_faixas.isChecked():
            return []
        valores = []
        for parte in re.split(r"[;\s]+", self.faixas.text().strip()):
            if not parte:
                continue
            try:
                v = float(parte.replace(",", "."))
            except ValueError:
                raise ValueError(f"'{parte}' não é um número válido. Use, por exemplo: 500; 1000")
            if v <= 0 or v >= self.distancia.value():
                raise ValueError(
                    f"O limite {parte} m deve ser maior que 0 e menor que a "
                    "distância do buffer."
                )
            valores.append(v)
        return sorted(set(valores))

    def checar(self):
        if self.rb_exist.isChecked():
            p = self.pasta_zi.text().strip()
            if not p or not os.path.isfile(os.path.join(p, "dados", GPKG_ZI)):
                QMessageBox.warning(
                    self, "Zona de interesse existente",
                    "Selecione a pasta do pacote (ZI_..._v00X).\n\n"
                    f"Ela deve conter o arquivo dados/{GPKG_ZI}."
                )
                return
            self.accept()
            return

        camadas = self.camadas_marcadas()
        if not camadas:
            QMessageBox.warning(self, "Imóveis", "Marque pelo menos uma camada de imóveis.")
            return
        problemas = []
        for c in camadas:
            if not c.crs().isValid():
                problemas.append(f"{c.name()}: CRS inválido. Defina o CRS da camada.")
            if c.isEditable():
                problemas.append(f"{c.name()}: camada em edição. Salve ou descarte as edições.")
            if self.rb_sel.isChecked() and c.selectedFeatureCount() == 0:
                problemas.append(f"{c.name()}: nenhuma feição selecionada.")
        if problemas:
            QMessageBox.warning(self, "Verifique as camadas", "\n".join("• " + p for p in problemas))
            return
        try:
            self.limites_faixas()
        except ValueError as e:
            QMessageBox.warning(self, "Faixas de distância", str(e))
            return
        if not self.nome.text().strip():
            QMessageBox.warning(self, "Nome-base", "Informe o nome-base.")
            return
        d = self.destino.text().strip()
        if not d or not os.path.isdir(d) or not os.access(d, os.W_OK):
            QMessageBox.warning(self, "Destino", "Selecione uma pasta de destino com permissão de gravação.")
            return
        self.accept()

    def config(self):
        if self.rb_exist.isChecked():
            return {"modo": "existente", "pasta_zi": os.path.normpath(self.pasta_zi.text().strip())}
        return {
            "modo": "nova",
            "camadas": self.camadas_marcadas(),
            "somente_selecionadas": self.rb_sel.isChecked(),
            "distancia": float(self.distancia.value()),
            "limites": self.limites_faixas(),
            "fuso": self.fuso.currentData(),
            "nome_base": normalizar(self.nome.text(), True, 50),
            "destino": os.path.normpath(self.destino.text().strip()),
            "carregar": self.chk_carregar.isChecked()
        }


# =============================================================================
# 13. INTERFACE - CATÁLOGO E DIAGNÓSTICO (FASE 2)
# =============================================================================

class JanelaCatalogo(QDialog):
    COL_INCLUIR, COL_CAMADA, COL_GEOM, COL_CRS, COL_FEICOES, COL_TEMA, COL_MODO, \
        COL_NOME, COL_FONTE, COL_ESCALA, COL_DATA, COL_DIAG = range(12)
    TITULOS = [
        "Incluir", "Camada", "Geometria", "CRS", "Feições", "Tema", "Modo",
        "Nome de saída", "Fonte", "Escala", "Data-base", "Diagnóstico",
    ]

    def __init__(self, pacote, itens, parent=None):
        super().__init__(parent)
        self.pacote = pacote
        self.itens = itens
        self.alvos = Alvos(pacote)
        self.log = os.path.join(pacote["pasta"], "logs", LOG)
        self.ultimo_diagnostico = None
        self.setWindowTitle(f"{FERRAMENTA} v{VERSAO} - Catálogo de camadas")
        self.resize(1280, 640)
        self.setWindowModality(Qt.ApplicationModal)
        L = QVBoxLayout(self)

        dist = f"{numero_br(pacote['distancia'], 0)} m" if pacote["distancia"] else "não informada"
        topo = QLabel(
            f"<b>Pacote:</b> {pacote['nome']} &nbsp;|&nbsp; <b>CRS:</b> {pacote['crs'].authid()} "
            f"&nbsp;|&nbsp; <b>ZI:</b> {dist} &nbsp;|&nbsp; <b>Imóveis:</b> {pacote['n_imoveis']}<br>"
            "Revise tema, modo e nome de saída. Linhas em amarelo no tema não foram "
            "reconhecidas pelas regras. O diagnóstico apenas lê as camadas e grava "
            "<i>diagnostico_zi.csv</i> na pasta do pacote. <b>Gerar base</b> grava um "
            "GeoPackage por tema em <i>dados/</i> (camadas sem ocorrência não geram tabela)."
        )
        topo.setWordWrap(True)
        L.addWidget(topo)

        self.tabela = QTableWidget(len(itens), len(self.TITULOS))
        self.tabela.setHorizontalHeaderLabels(self.TITULOS)
        self.tabela.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tabela.verticalHeader().setVisible(False)
        for r, item in enumerate(itens):
            self.montar_linha(r, item)
        self.tabela.resizeColumnsToContents()
        self.tabela.setColumnWidth(self.COL_CAMADA, 240)
        self.tabela.setColumnWidth(self.COL_NOME, 200)
        for col in (self.COL_FONTE, self.COL_ESCALA, self.COL_DATA):
            self.tabela.setColumnWidth(col, 110)
        self.tabela.horizontalHeader().setSectionResizeMode(self.COL_DIAG, QHeaderView.Stretch)
        L.addWidget(self.tabela)

        self.status = QLabel(f"{len(itens)} camada(s) no catálogo.")
        L.addWidget(self.status)

        h = QHBoxLayout()
        for texto, funcao in [
            ("Marcar todas", lambda: self.marcar(True)),
            ("Desmarcar todas", lambda: self.marcar(False)),
            ("Carregar receita...", self.carregar_receita),
            ("Salvar receita...", self.salvar_receita),
        ]:
            b = QPushButton(texto)
            b.clicked.connect(funcao)
            h.addWidget(b)
        h.addStretch()
        self.bt_diag = QPushButton("Diagnosticar")
        self.bt_diag.setDefault(True)
        self.bt_diag.clicked.connect(self.diagnosticar)
        h.addWidget(self.bt_diag)
        self.chk_base = QCheckBox("Carregar a base no projeto")
        self.chk_base.setChecked(True)
        h.addWidget(self.chk_base)
        self.bt_base = QPushButton("Gerar base")
        self.bt_base.clicked.connect(self.gerar_base)
        h.addWidget(self.bt_base)
        b = QPushButton("Fechar")
        b.clicked.connect(self.accept)
        h.addWidget(b)
        L.addLayout(h)

    # --- Montagem e leitura da tabela ---------------------------------------
    @staticmethod
    def celula(texto, editavel=False):
        it = QTableWidgetItem(str(texto))
        flags = Qt.ItemIsEnabled | Qt.ItemIsSelectable
        if editavel:
            flags |= Qt.ItemIsEditable
        it.setFlags(flags)
        return it

    def montar_linha(self, r, item):
        c = item["camada"]
        bloqueada = item["bloqueio"] is not None

        chk = QTableWidgetItem()
        if bloqueada:
            chk.setFlags(Qt.NoItemFlags)
            chk.setCheckState(Qt.Unchecked)
        else:
            chk.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
            chk.setCheckState(Qt.Unchecked if item.get("duplicada_de") else Qt.Checked)
        self.tabela.setItem(r, self.COL_INCLUIR, chk)

        nome = self.celula(c.name())
        nome.setToolTip(c.publicSource())
        self.tabela.setItem(r, self.COL_CAMADA, nome)
        self.tabela.setItem(r, self.COL_GEOM, self.celula(tipo_geometria(c)))
        self.tabela.setItem(r, self.COL_CRS, self.celula(c.crs().authid() if c.crs().isValid() else "-"))
        n = c.featureCount()
        self.tabela.setItem(r, self.COL_FEICOES, self.celula(n if n >= 0 else "?"))

        ct = QComboBox()
        for chave, rotulo in TEMAS.items():
            ct.addItem(rotulo, chave)
        ct.setCurrentIndex(ct.findData(item["tema"]))
        ct.setToolTip(f"Sugestão por: {item['regra']}")
        if item["tema"] == TEMA_OUTROS:
            ct.setStyleSheet("background-color: #fff2c0;")
        cm = QComboBox()
        for chave, rotulo in MODOS.items():
            cm.addItem(rotulo, chave)
        cm.setCurrentIndex(cm.findData(item["modo"]))
        # Ao trocar o tema, o modo volta ao padrão do novo tema
        ct.currentIndexChanged.connect(
            lambda _i, ct=ct, cm=cm: (
                cm.setCurrentIndex(cm.findData(MODO_PADRAO[ct.currentData()])),
                ct.setStyleSheet("")
            )
        )
        ct.setEnabled(not bloqueada)
        cm.setEnabled(not bloqueada)
        self.tabela.setCellWidget(r, self.COL_TEMA, ct)
        self.tabela.setCellWidget(r, self.COL_MODO, cm)

        self.tabela.setItem(r, self.COL_NOME, self.celula(item["nome_saida"], not bloqueada))
        for col in (self.COL_FONTE, self.COL_ESCALA, self.COL_DATA):
            self.tabela.setItem(r, col, self.celula("", not bloqueada))
        self.tabela.item(r, self.COL_ESCALA).setToolTip("Ex.: 1:250.000")
        self.tabela.item(r, self.COL_DATA).setToolTip("Ex.: 2025-06 ou 2025-06-30")

        if bloqueada:
            texto_diag = f"BLOQUEADA: {item['bloqueio']}"
        elif item.get("duplicada_de"):
            texto_diag = f"DUPLICADA de '{item['duplicada_de']}' (mesma origem e filtro) - desmarcada"
        else:
            texto_diag = ""
        diag = self.celula(texto_diag)
        if bloqueada:
            for col in (self.COL_CAMADA, self.COL_GEOM, self.COL_CRS, self.COL_FEICOES, self.COL_DIAG):
                cel = self.tabela.item(r, col) if col != self.COL_DIAG else diag
                cel.setForeground(QBrush(QColor("#9a9a9a")))
        self.tabela.setItem(r, self.COL_DIAG, diag)

    def linha(self, r):
        """Lê a configuração atual de uma linha."""
        texto = lambda col: self.tabela.item(r, col).text().strip()
        return {
            "linha": r,
            "camada": self.itens[r]["camada"],
            "bloqueio": self.itens[r]["bloqueio"],
            "incluir": self.tabela.item(r, self.COL_INCLUIR).checkState() == Qt.Checked,
            "tema": self.tabela.cellWidget(r, self.COL_TEMA).currentData(),
            "modo": self.tabela.cellWidget(r, self.COL_MODO).currentData(),
            "nome_saida": texto(self.COL_NOME),
            "fonte": texto(self.COL_FONTE),
            "escala": texto(self.COL_ESCALA),
            "data_base": texto(self.COL_DATA),
        }

    def marcar(self, estado):
        for r in range(self.tabela.rowCount()):
            if self.itens[r]["bloqueio"] is None:
                self.tabela.item(r, self.COL_INCLUIR).setCheckState(Qt.Checked if estado else Qt.Unchecked)

    def validar(self, linhas):
        """Normaliza os nomes de saída e verifica duplicidade dentro do tema."""
        erros, vistos = [], {}
        for x in linhas:
            if not x["nome_saida"]:
                erros.append(f"{x['camada'].name()}: informe o nome de saída.")
                continue
            nome = normalizar(x["nome_saida"], False, 50)
            if nome != x["nome_saida"]:
                x["nome_saida"] = nome
                self.tabela.item(x["linha"], self.COL_NOME).setText(nome)
            chave = (x["tema"], nome)
            if chave in vistos:
                erros.append(
                    f"'{nome}' repetido no tema {TEMAS[x['tema']]}: "
                    f"{vistos[chave]} e {x['camada'].name()}."
                )
            else:
                vistos[chave] = x["camada"].name()
        return erros

    # --- Diagnóstico --------------------------------------------------------
    def mostrar_resultado(self, r, res):
        rotulo, cor = RESULTADOS[res["resultado"]]
        if res["resultado"] == "ERRO":
            texto = f"{rotulo}: {' | '.join(res['obs'])}"
        else:
            texto = (
                f"{rotulo} · na ZI: {res['na_zi']} · no imóvel: {res['imovel']} "
                f"· entorno: {res['entorno']} · {res['tempo_s']:.1f} s"
            )
            if res["obs"]:
                texto += " · " + " | ".join(res["obs"])
        cel = self.celula(texto)
        cel.setBackground(QBrush(QColor(cor)))
        cel.setToolTip(texto)
        self.tabela.setItem(r, self.COL_DIAG, cel)

    def diagnosticar(self):
        todas = [self.linha(r) for r in range(self.tabela.rowCount())]
        escolhidas = [x for x in todas if x["incluir"] and x["bloqueio"] is None]
        if not escolhidas:
            QMessageBox.warning(self, "Diagnóstico", "Marque pelo menos uma camada.")
            return
        erros = self.validar(escolhidas)
        if erros:
            QMessageBox.warning(self, "Nomes de saída", "\n".join("• " + e for e in erros))
            return

        n = len(escolhidas)
        prog = QProgressDialog("Preparando...", "Cancelar", 0, n, self)
        prog.setWindowTitle("Diagnóstico da zona de interesse")
        prog.setWindowModality(Qt.WindowModal)
        prog.setMinimumDuration(0)
        resultados = []
        logar(self.log, f"Diagnóstico iniciado: {n} camada(s).")
        try:
            for i, x in enumerate(escolhidas):
                nome = x["camada"].name()
                prog.setValue(i)
                prog.setLabelText(f"Camada {i + 1} de {n}: {nome}")
                QApplication.processEvents()
                if prog.wasCanceled():
                    raise InterruptedError

                def aviso(lidas, i=i, nome=nome):
                    prog.setLabelText(f"Camada {i + 1} de {n}: {nome}\n{lidas} feição(ões) lida(s)")
                    QApplication.processEvents()
                    if prog.wasCanceled():
                        raise InterruptedError

                res = diagnosticar_camada(x["camada"], self.alvos, aviso)
                resultados.append((x, res))
                self.mostrar_resultado(x["linha"], res)
                logar(
                    self.log,
                    f"{nome}: {res['resultado']} (na ZI {res['na_zi']}, imóvel {res['imovel']}, "
                    f"{res['tempo_s']:.1f} s)"
                )
            prog.setValue(n)
        except InterruptedError:
            prog.close()
            logar(self.log, "Diagnóstico cancelado pelo usuário. Nenhum CSV gravado.")
            QMessageBox.information(self, "Diagnóstico", "Diagnóstico cancelado. Nenhum relatório foi gravado.")
            return
        finally:
            prog.close()

        # Camadas bloqueadas também entram no relatório, para rastreabilidade
        for x in todas:
            if x["bloqueio"] is not None:
                resultados.append((x, {"resultado": "BLOQUEADA", "obs": [x["bloqueio"]]}))

        try:
            caminho = gravar_csv_diagnostico(self.pacote, resultados)
        except OSError as e:
            QMessageBox.critical(
                self, "Diagnóstico",
                f"O diagnóstico terminou, mas o CSV não pôde ser gravado.\n\n{e}\n\n"
                "Verifique se a pasta do pacote está acessível e se o arquivo não está aberto no Excel."
            )
            return
        logar(self.log, f"Diagnóstico gravado: {caminho}")
        self.ultimo_diagnostico = resultados

        cont = Counter(r["resultado"] for _, r in resultados)
        intersectam = [
            f"• {x['camada'].name()} ({r['imovel']} feição(ões))"
            for x, r in resultados if r["resultado"] == "INTERSECTA_IMOVEL"
        ]
        texto = (
            f"Camadas avaliadas: {n}\n"
            f"Intersectam imóvel: {cont['INTERSECTA_IMOVEL']}\n"
            f"Somente no entorno: {cont['SOMENTE_ENTORNO']}\n"
            f"Sem ocorrência na ZI: {cont['SEM_OCORRENCIA']}\n"
            f"Erro: {cont['ERRO']}\n"
            f"Bloqueadas (não avaliadas): {cont['BLOQUEADA']}\n"
        )
        if intersectam:
            texto += "\nCamadas que intersectam os imóveis:\n" + "\n".join(intersectam[:15])
            if len(intersectam) > 15:
                texto += f"\n... e mais {len(intersectam) - 15}"
            texto += "\n"
        texto += (
            f"\nRelatório: {caminho}\n\n"
            "'Sem ocorrência' vale para esta camada e esta versão da fonte. "
            "Não substitui a consulta às bases oficiais atualizadas."
        )
        self.status.setText(
            f"Último diagnóstico: {n} camada(s) · {cont['INTERSECTA_IMOVEL']} intersectam imóvel · "
            f"{cont['SOMENTE_ENTORNO']} só entorno · {cont['SEM_OCORRENCIA']} sem ocorrência · "
            f"CSV: {os.path.basename(caminho)}"
        )
        QMessageBox.information(self, "Diagnóstico concluído", texto)

    # --- Fase 3: base temática ---------------------------------------------
    def gerar_base(self):
        todas = [self.linha(r) for r in range(self.tabela.rowCount())]
        escolhidas = [x for x in todas if x["incluir"] and x["bloqueio"] is None]
        if not escolhidas:
            QMessageBox.warning(self, "Gerar base", "Marque pelo menos uma camada.")
            return
        erros = self.validar(escolhidas)
        if erros:
            QMessageBox.warning(self, "Nomes de saída", "\n".join("• " + e for e in erros))
            return

        # Tabelas já existentes (geradas antes) e tabelas abertas no projeto
        pasta_dados = os.path.join(self.pacote["pasta"], "dados")
        existentes = {}
        try:
            for x in escolhidas:
                x["gpkg"] = os.path.normpath(os.path.join(pasta_dados, f"{x['tema']}.gpkg"))
                if x["gpkg"] not in existentes:
                    existentes[x["gpkg"]] = tabelas_gpkg(x["gpkg"])
                x["conflito"] = x["nome_saida"].lower() in existentes[x["gpkg"]]
        except Exception as e:
            QMessageBox.critical(self, "Gerar base", str(e))
            return
        abertas = tabelas_carregadas(pasta_dados)
        em_uso = [
            x for x in escolhidas
            if x["conflito"] and {
                (os.path.normcase(x["gpkg"]), x["nome_saida"].lower()),
                (os.path.normcase(x["gpkg"]), "*"),
            } & abertas
        ]
        if em_uso:
            QMessageBox.warning(
                self, "Gerar base",
                "Estas tabelas já existem e estão abertas no projeto:\n\n"
                + "\n".join(f"• {os.path.basename(x['gpkg'])} > {x['nome_saida']}" for x in em_uso[:15])
                + "\n\nRemova-as do painel de Camadas e clique em Gerar base novamente."
            )
            return

        por_tema = Counter(x["tema"] for x in escolhidas)
        texto = (
            f"Serão processadas {len(escolhidas)} camada(s):\n"
            + "\n".join(f"• {TEMAS[t]}: {q}" for t, q in sorted(por_tema.items()))
        )
        conflitos = [x for x in escolhidas if x["conflito"]]
        if conflitos:
            texto += (
                "\n\nTabelas geradas antes por este script que serão SUBSTITUÍDAS:\n"
                + "\n".join(f"• {os.path.basename(x['gpkg'])} > {x['nome_saida']}" for x in conflitos[:15])
                + (f"\n... e mais {len(conflitos) - 15}" if len(conflitos) > 15 else "")
            )
        texto += (
            f"\n\nCRS de saída: {self.pacote['crs'].authid()} - {self.pacote['crs'].description()}\n"
            "Camadas sem ocorrência não geram tabela; ficam registradas em resumo_tematico.\n"
            "As camadas de origem não são alteradas.\n\nContinuar?"
        )
        if QMessageBox.question(self, "Gerar base temática", texto,
                                QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes) != QMessageBox.Yes:
            return

        # --- Processamento em memória (pode ser cancelado) -------------------
        n = len(escolhidas)
        prog = QProgressDialog("Preparando...", "Cancelar", 0, n, self)
        prog.setWindowTitle("Gerando base temática")
        prog.setWindowModality(Qt.WindowModal)
        prog.setMinimumDuration(0)
        med = medidor(self.pacote["crs"])
        resultados = []
        logar(self.log, f"Geração da base iniciada: {n} camada(s).")
        try:
            for i, x in enumerate(escolhidas):
                nome = x["camada"].name()
                prog.setValue(i)
                prog.setLabelText(f"Camada {i + 1} de {n}: {nome}")
                QApplication.processEvents()
                if prog.wasCanceled():
                    raise InterruptedError

                def aviso(lidas, i=i, nome=nome):
                    prog.setLabelText(f"Camada {i + 1} de {n}: {nome}\n{lidas} feição(ões) lida(s)")
                    QApplication.processEvents()
                    if prog.wasCanceled():
                        raise InterruptedError

                try:
                    res = extrair_camada(x["camada"], x["modo"], self.pacote, self.alvos, med, aviso)
                except InterruptedError:
                    raise
                except Exception as e:
                    res = {"erro": str(e)}
                resultados.append((x, res))
                logar(
                    self.log,
                    f"{nome}: {resultado_extracao(res)}"
                    + (f" ({len(res['linhas'])} feição(ões))" if not res.get("erro") else f" - {res['erro']}")
                )
            prog.setValue(n)
        except InterruptedError:
            logar(self.log, "Geração cancelada pelo usuário. Nada foi gravado.")
            QMessageBox.information(self, "Gerar base", "Geração cancelada. Nada foi gravado.")
            return
        finally:
            prog.close()

        # --- Gravação (sem cancelamento, para não deixar tabelas pela metade) --
        gravadas, removidas = [], []
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            for x, res in resultados:
                if res.get("erro"):
                    continue
                if res["linhas"]:
                    gravar_tabela_tematica(self.pacote, x["gpkg"], x["nome_saida"], res)
                    gravadas.append((x["tema"], x["nome_saida"], x["gpkg"]))
                    logar(self.log, f"Gravada e validada: {os.path.basename(x['gpkg'])} > {x['nome_saida']} ({len(res['linhas'])})")
                elif x["conflito"]:
                    # Agora sem ocorrência: a tabela antiga ficaria desatualizada
                    remover_tabela(x["gpkg"], x["nome_saida"])
                    removidas.append(x["nome_saida"])
                    logar(self.log, f"Tabela antiga removida (agora sem ocorrência): {x['nome_saida']}")
            gravar_resumo_tematico(self.pacote, resultados)
            logar(self.log, "resumo_tematico atualizado.")
        except Exception as e:
            logar(self.log, f"ERRO na gravação: {e}")
            QMessageBox.critical(
                self, "Gerar base",
                f"Falha na gravação.\n\n{e}\n\n"
                f"Tabelas já gravadas nesta execução: {len(gravadas)}.\n"
                "A tabela resumo_tematico não foi atualizada. Corrija o problema e "
                "clique em Gerar base novamente; as tabelas existentes serão substituídas."
            )
            return
        finally:
            QApplication.restoreOverrideCursor()

        if self.chk_base.isChecked() and gravadas:
            carregar_base(self.pacote, gravadas)

        cont = Counter(resultado_extracao(res) for _, res in resultados)
        corrigidas = sum((res.get("est") or {}).get("corrigidas", 0) for _, res in resultados)
        com_erro = [f"• {x['camada'].name()}: {res['erro']}" for x, res in resultados if res.get("erro")]
        texto = (
            f"Tabelas gravadas: {len(gravadas)} em {len({g for _, _, g in gravadas})} GeoPackage(s)\n"
            f"Intersectam imóvel: {cont['INTERSECTA_IMOVEL']}\n"
            f"Somente entorno: {cont['SOMENTE_ENTORNO']}\n"
            f"Sem ocorrência (sem tabela): {cont['SEM_OCORRENCIA']}\n"
            f"Erro: {cont['ERRO']}\n"
            f"Geometrias corrigidas na cópia: {corrigidas}\n"
        )
        if removidas:
            texto += f"Tabelas antigas removidas (agora sem ocorrência): {len(removidas)}\n"
        if com_erro:
            texto += "\nCamadas com erro:\n" + "\n".join(com_erro[:10]) + "\n"
        texto += (
            f"\nPasta: {pasta_dados}\n"
            f"Resumo: {GPKG_ZI} > resumo_tematico\n\n"
            "As camadas de origem não foram alteradas."
        )
        self.status.setText(
            f"Base gerada: {len(gravadas)} tabela(s) · {cont['SEM_OCORRENCIA']} sem ocorrência · "
            f"{cont['ERRO']} erro(s)"
        )
        QMessageBox.information(self, "Base temática concluída", texto)

    # --- Receitas -----------------------------------------------------------
    def salvar_receita(self):
        caminho, _ = QFileDialog.getSaveFileName(
            self, "Salvar receita",
            os.path.join(self.pacote["pasta"], "receita_catalogo.json"),
            "Receita JSON (*.json)"
        )
        if not caminho:
            return
        if not caminho.lower().endswith(".json"):
            caminho += ".json"
            if os.path.exists(caminho) and QMessageBox.question(
                self, "Salvar receita", f"{caminho}\n\njá existe. Substituir?"
            ) != QMessageBox.Yes:
                return
        itens = []
        for r in range(self.tabela.rowCount()):
            x = self.linha(r)
            if x["bloqueio"] is not None or self.itens[r].get("duplicada_de"):
                continue
            itens.append({
                "camada": x["camada"].name(),
                "origem": x["camada"].publicSource(),
                "provedor": x["camada"].providerType(),
                "incluir": x["incluir"],
                "tema": x["tema"],
                "modo": x["modo"],
                "nome_saida": normalizar(x["nome_saida"], False, 50) if x["nome_saida"] else "",
                "fonte": x["fonte"],
                "escala": x["escala"],
                "data_base": x["data_base"],
            })
        dados = {
            "ferramenta": f"{FERRAMENTA} v{VERSAO}",
            "tipo": "receita_catalogo",
            "versao_receita": 1,
            "criado_em": agora(),
            "pacote_de_referencia": self.pacote["nome"],
            "itens": itens,
        }
        try:
            with open(caminho, "w", encoding="utf-8") as f:
                json.dump(dados, f, ensure_ascii=False, indent=2)
        except OSError as e:
            QMessageBox.critical(self, "Salvar receita", f"Não foi possível gravar a receita.\n\n{e}")
            return
        logar(self.log, f"Receita salva: {caminho} ({len(itens)} camada(s))")
        QMessageBox.information(self, "Salvar receita", f"Receita salva com {len(itens)} camada(s).\n\n{caminho}")

    def carregar_receita(self):
        caminho, _ = QFileDialog.getOpenFileName(
            self, "Carregar receita", self.pacote["pasta"], "Receita JSON (*.json)"
        )
        if not caminho:
            return
        try:
            with open(caminho, "r", encoding="utf-8") as f:
                dados = json.load(f)
            itens = dados["itens"]
            if dados.get("tipo") != "receita_catalogo" or not isinstance(itens, list):
                raise ValueError
        except (OSError, ValueError, KeyError, TypeError):
            QMessageBox.warning(
                self, "Carregar receita",
                "O arquivo não é uma receita válida deste script."
            )
            return

        # Reconhecimento: 1) mesma origem; 2) mesmo nome de camada (se único)
        por_origem = {chave_origem(i.get("origem")): i for i in itens if i.get("origem")}
        por_nome = {}
        for i in itens:
            por_nome.setdefault(str(i.get("camada", "")).lower(), []).append(i)

        usados, via_origem, via_nome = set(), 0, 0
        for r in range(self.tabela.rowCount()):
            if self.itens[r]["bloqueio"] is not None or self.itens[r].get("duplicada_de"):
                continue
            c = self.itens[r]["camada"]
            item = por_origem.get(chave_origem(c.publicSource()))
            if item is not None:
                via_origem += 1
            else:
                candidatos = por_nome.get(c.name().lower(), [])
                if len(candidatos) == 1:
                    item = candidatos[0]
                    via_nome += 1
            if item is None:
                continue
            usados.add(id(item))

            ct = self.tabela.cellWidget(r, self.COL_TEMA)
            cm = self.tabela.cellWidget(r, self.COL_MODO)
            if item.get("tema") in TEMAS:
                ct.setCurrentIndex(ct.findData(item["tema"]))   # pode redefinir o modo
            if item.get("modo") in MODOS:
                cm.setCurrentIndex(cm.findData(item["modo"]))   # por isso vem depois
            self.tabela.item(r, self.COL_INCLUIR).setCheckState(
                Qt.Checked if item.get("incluir", True) else Qt.Unchecked
            )
            if item.get("nome_saida"):
                self.tabela.item(r, self.COL_NOME).setText(str(item["nome_saida"]))
            self.tabela.item(r, self.COL_FONTE).setText(str(item.get("fonte", "")))
            self.tabela.item(r, self.COL_ESCALA).setText(str(item.get("escala", "")))
            self.tabela.item(r, self.COL_DATA).setText(str(item.get("data_base", "")))

        sem_camada = [str(i.get("camada")) for i in itens if id(i) not in usados]
        logar(self.log, f"Receita carregada: {caminho} (origem {via_origem}, nome {via_nome})")
        texto = (
            f"Camadas reconhecidas: {via_origem + via_nome}\n"
            f"  • pela origem: {via_origem}\n"
            f"  • pelo nome: {via_nome}\n"
            f"Itens da receita sem camada no projeto: {len(sem_camada)}"
        )
        if sem_camada:
            texto += "\n" + "\n".join("  - " + s for s in sem_camada[:15])
            if len(sem_camada) > 15:
                texto += f"\n  ... e mais {len(sem_camada) - 15}"
        texto += "\n\nCamadas não reconhecidas mantêm a sugestão automática."
        QMessageBox.information(self, "Carregar receita", texto)


# =============================================================================
# 14. PROCESSAMENTO PRINCIPAL
# =============================================================================

try:
    print("\n" + "=" * 78)
    print(f"{FERRAMENTA.upper()} - v{VERSAO} - FASES 1 A 3")
    print("=" * 78)

    janela = JanelaZI(camadas_poligonais(), iface.mainWindow())
    if janela.exec_() != QDialog.Accepted:
        raise InterruptedError("Operação cancelada pelo usuário.")
    cfg = janela.config()

    if cfg["modo"] == "nova":
        pasta = gerar_zona(cfg)
        ids_imoveis = {c.id() for c in cfg["camadas"]}
        if QMessageBox.question(
            iface.mainWindow(), "Zona de interesse concluída",
            "Zona de interesse gerada e validada.\n\n"
            f"{pasta}\n\n"
            "As camadas originais não foram alteradas.\n\n"
            "Abrir agora o catálogo de camadas (diagnóstico e base temática)?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes
        ) != QMessageBox.Yes:
            raise InterruptedError(
                "Catálogo não aberto. Para diagnosticar depois, execute o script "
                "e escolha 'Usar zona de interesse existente'."
            )
    else:
        pasta = cfg["pasta_zi"]
        ids_imoveis = set()

    pacote = ler_pacote(pasta)
    itens = montar_catalogo(pacote, ids_imoveis)
    if not itens:
        raise Exception(
            "Nenhuma camada vetorial disponível para o catálogo.\n\n"
            "Carregue no projeto as camadas temáticas (hidrografia, UCs, SIGMINE etc.) "
            "e execute novamente com 'Usar zona de interesse existente'."
        )
    print(f"Catálogo: {len(itens)} camada(s) | Pacote: {pacote['nome']}")
    JanelaCatalogo(pacote, itens, iface.mainWindow()).exec_()
    print("Catálogo encerrado.")

except InterruptedError as e:
    print(str(e) or "Operação cancelada pelo usuário.")
    QgsMessageLog.logMessage(str(e) or "Operação cancelada.", FERRAMENTA, Qgis.Warning)

except Exception as e:
    print("\n" + "=" * 78 + "\nERRO NO MONTADOR DE BASE DA ZI\n" + "=" * 78)
    print(str(e))
    QgsMessageLog.logMessage(str(e), FERRAMENTA, Qgis.Critical)
    QMessageBox.critical(
        iface.mainWindow(), "Erro no Montador de Base da ZI",
        f"Não foi possível concluir.\n\n{e}\n\nAs camadas originais não foram modificadas."
    )
