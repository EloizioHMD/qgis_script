# -*- coding: utf-8 -*-
"""
===============================================================================
Montador de Base Territorial da Zona de Interesse (ZI)
Fase 1 - Zona de interesse
Versão: 0.1.0
Autor: Eloízio Dantas
QGIS: 3.34 LTR ou superior (desenvolvido para 3.44)

Executa:
- seleção de uma ou mais camadas poligonais de imóveis, em CRS diversos;
- escolha do CRS de cálculo e de saída: SIRGAS 2000 / UTM (fuso automático
  pelo centro da extensão dos imóveis ou escolhido pelo usuário);
- reprojeção das CÓPIAS dos imóveis e correção de geometrias inválidas
  somente na cópia;
- envoltória por casca convexa da união dos imóveis;
- zona de interesse por buffer da envoltória (padrão 2.000 m);
- faixas de distância opcionais, medidas a partir da borda da envoltória;
- áreas e perímetros elipsoidais (GRS80);
- gravação de dados/00_zona_interesse.gpkg em pasta versionada;
- carregamento opcional do resultado no projeto, em grupo próprio.

Não altera as camadas originais. Nunca sobrescreve pastas existentes.

Próximas fases (mesmo arquivo):
- Fase 2: catálogo de camadas temáticas e diagnóstico prévio;
- Fase 3: motor de recorte/extração e GPKGs temáticos (01 a 08 e 99);
- Fase 4: projeto QGZ, estilos, inventário, manifesto e hashes.
===============================================================================
"""

# =============================================================================
# 1. IMPORTAÇÕES
# =============================================================================

import gc
import json
import math
import os
import re
import shutil
import time
import unicodedata
from datetime import datetime

from qgis.core import (
    Qgis,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsDistanceArea,
    QgsFeature,
    QgsField,
    QgsFillSymbol,
    QgsGeometry,
    QgsMapLayerType,
    QgsMessageLog,
    QgsProject,
    QgsRectangle,
    QgsSingleSymbolRenderer,
    QgsVectorFileWriter,
    QgsVectorLayer,
    QgsWkbTypes
)
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtWidgets import (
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
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QProgressDialog,
    QPushButton,
    QRadioButton,
    QVBoxLayout
)
from qgis.utils import iface

# A validação final das tabelas usa o GDAL/OGR distribuído com o QGIS.
# Ele abre e FECHA o arquivo explicitamente, evitando que o Windows mantenha
# o GeoPackage bloqueado na hora de renomear a pasta.
from osgeo import ogr

# Tipos de campo: a partir do QGIS 3.38 o QgsField usa QMetaType;
# versões anteriores usam QVariant.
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


# =============================================================================
# 2. CONFIGURAÇÕES
# =============================================================================

VERSAO = "0.1.0"
FERRAMENTA = "Montador de Base da Zona de Interesse"
GPKG_ZI = "00_zona_interesse.gpkg"
LOG = "montador_zi.log"

DISTANCIA_PADRAO_M = 2000.0
FAIXAS_PADRAO = "500; 1000"
SEGMENTOS_BUFFER = 24          # segmentos por quarto de círculo
ELIPSOIDE = "GRS80"            # elipsoide do SIRGAS 2000
CRS_GEOGRAFICO = "EPSG:4674"   # SIRGAS 2000 geográfico

# Fusos UTM do território brasileiro
FUSOS_SUL = range(17, 26)      # 17S a 25S -> EPSG:31977 a 31985
FUSOS_NORTE = range(18, 23)    # 18N a 22N -> EPSG:31972 a 31976

LIMITACOES = (
    "Base técnica e cartográfica. A zona de interesse não equivale a área de "
    "influência regulatória (AID/AII) sem definição em estudo ou norma. "
    "Exatidão posicional limitada à das fontes dos imóveis."
)


# =============================================================================
# 3. FUNÇÕES UTILITÁRIAS
# =============================================================================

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
    texto = re.sub(r"_+", "_", texto).strip("_") or "projeto"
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
    with open(arquivo, "a", encoding="utf-8") as f:
        f.write(linha + "\n")


def proxima_pasta(destino, base):
    """Retorna nome, pasta final e pasta temporária sem conflito."""
    data = datetime.now().strftime("%Y%m%d")
    n = 1
    while True:
        nome = f"ZI_{base}_{data}_v{n:03d}"
        final = os.path.join(destino, nome)
        temp = final + "_EM_MONTAGEM"
        if not os.path.exists(final) and not os.path.exists(temp):
            return nome, final, temp
        n += 1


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
    """
    Define o CRS de cálculo a partir do centro da extensão dos imóveis,
    em SIRGAS 2000 geográfico, mesma lógica do Seletor Automático de UTM.
    """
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
# 5. LEITURA E PREPARAÇÃO DOS IMÓVEIS
# =============================================================================

def camadas_poligonais():
    return sorted(
        [
            c for c in QgsProject.instance().mapLayers().values()
            if c.type() == QgsMapLayerType.VectorLayer
            and c.isValid()
            and c.isSpatial()
            and QgsWkbTypes.geometryType(c.wkbType()) == QgsWkbTypes.PolygonGeometry
        ],
        key=lambda c: c.name().lower()
    )


def ler_imoveis(camadas, somente_selecionadas, prog):
    """
    Lê as feições e calcula a extensão em SIRGAS 2000 geográfico.
    Nada é gravado nas camadas de origem.
    """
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
    """
    Reprojeta as cópias para o CRS de cálculo, remove Z/M, corrige
    geometrias inválidas somente na cópia e converte para multipolígono.
    """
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

        # A base da zona de interesse é 2D
        g.get().dropZValue()
        g.get().dropMValue()

        corrigida = False
        if not g.isGeosValid():
            g = g.makeValid()
            if (
                g is not None and not g.isNull() and not g.isEmpty()
                and QgsWkbTypes.geometryType(g.wkbType()) != QgsWkbTypes.PolygonGeometry
            ):
                # makeValid pode devolver coleção; mantém só as partes poligonais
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
# 6. ENVOLTÓRIA, ZONA DE INTERESSE E FAIXAS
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
    """
    Une os imóveis, gera a casca convexa (envoltória), aplica o buffer e
    gera as faixas de distância medidas a partir da borda da envoltória.
    """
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
    # addFeatures devolve (bool, feições): é preciso ler o primeiro valor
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

    # Aproxima o mapa da zona de interesse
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
# 9. INTERFACE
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


class JanelaZI(QDialog):
    def __init__(self, candidatas, parent=None):
        super().__init__(parent)
        self.candidatas = {c.id(): c for c in candidatas}
        self.setWindowTitle(f"{FERRAMENTA} v{VERSAO} - Fase 1")
        self.setMinimumWidth(700)
        self.setWindowModality(Qt.ApplicationModal)
        L = QVBoxLayout(self)

        intro = QLabel(
            "<b>Fase 1 - Zona de interesse.</b> Marque as camadas de imóveis. "
            "O script gera a envoltória (casca convexa) e a zona de interesse "
            "por buffer, em SIRGAS 2000 / UTM. As camadas originais não são alteradas."
        )
        intro.setWordWrap(True)
        L.addWidget(intro)

        # --- 1. Imóveis ------------------------------------------------------
        gi = QGroupBox("1. Camadas de imóveis")
        li = QVBoxLayout(gi)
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
        L.addWidget(gi)

        # --- 2. Zona de interesse --------------------------------------------
        gz = QGroupBox("2. Zona de interesse")
        fz = QFormLayout(gz)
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
        L.addWidget(gz)

        # --- 3. Saída --------------------------------------------------------
        gs = QGroupBox("3. Saída")
        fs = QFormLayout(gs)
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
        L.addWidget(gs)

        nota = QLabel(
            "<i>Envoltória: casca convexa da união dos imóveis. Faixas medidas "
            "a partir da borda da envoltória. Áreas e perímetros elipsoidais (GRS80). "
            "Antes de gravar, um resumo será exibido para confirmação.</i>"
        )
        nota.setWordWrap(True)
        L.addWidget(nota)

        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.button(QDialogButtonBox.Ok).setText("Gerar zona de interesse")
        bb.button(QDialogButtonBox.Cancel).setText("Cancelar")
        bb.accepted.connect(self.checar)
        bb.rejected.connect(self.reject)
        L.addWidget(bb)

    def escolher(self):
        p = QFileDialog.getExistingDirectory(self, "Selecionar pasta de destino", os.path.expanduser("~"))
        if p:
            self.destino.setText(p)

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
        return {
            "camadas": self.camadas_marcadas(),
            "somente_selecionadas": self.rb_sel.isChecked(),
            "distancia": float(self.distancia.value()),
            "limites": self.limites_faixas(),
            "fuso": self.fuso.currentData(),
            "nome_base": normalizar(self.nome.text(), True, 50),
            "destino": self.destino.text().strip(),
            "carregar": self.chk_carregar.isChecked()
        }


# =============================================================================
# 10. PROCESSAMENTO PRINCIPAL
# =============================================================================

pasta_temp = None
try:
    print("\n" + "=" * 78)
    print(f"{FERRAMENTA.upper()} - v{VERSAO} - FASE 1: ZONA DE INTERESSE")
    print("=" * 78)

    candidatas = camadas_poligonais()
    if not candidatas:
        raise Exception(
            "Nenhuma camada poligonal válida foi encontrada no projeto.\n\n"
            "Carregue a(s) camada(s) de imóveis e execute novamente."
        )

    janela = JanelaZI(candidatas, iface.mainWindow())
    if janela.exec_() != QDialog.Accepted:
        raise InterruptedError("Operação cancelada pelo usuário.")
    cfg = janela.config()
    camadas = cfg["camadas"]
    somente_sel = cfg["somente_selecionadas"]
    distancia = cfg["distancia"]

    # -------------------------------------------------------------------------
    # 10.1. CÁLCULO EM MEMÓRIA
    # -------------------------------------------------------------------------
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

    # -------------------------------------------------------------------------
    # 10.2. CONFIRMAÇÃO ANTES DE GRAVAR
    # -------------------------------------------------------------------------
    texto_faixas = (
        ", ".join(f["faixa"] for f in faixas) if faixas else "não geradas"
    )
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

    resposta = QMessageBox.question(
        iface.mainWindow(), "Confirmar zona de interesse", resumo,
        QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes
    )
    if resposta != QMessageBox.Yes:
        raise InterruptedError("Gravação cancelada pelo usuário.")

    # -------------------------------------------------------------------------
    # 10.3. MONTAGEM DO GEOPACKAGE EM PASTA TEMPORÁRIA
    # -------------------------------------------------------------------------
    nome_pacote, pasta_final, pasta_temp = proxima_pasta(cfg["destino"], cfg["nome_base"])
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

    # Imóveis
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

    # Envoltória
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

    # Zona de interesse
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

    # Faixas
    if faixas:
        camada_faixas = preencher(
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
        )
        saidas.append(("zi_faixas", camada_faixas))

    # Metadados (tabela sem geometria)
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
    camada_meta = preencher(
        camada_memoria("metadados", "None", None, [("chave", T_TEXTO), ("valor", T_TEXTO)]),
        [(None, [k, v]) for k, v in metadados]
    )
    saidas.append(("metadados", camada_meta))

    # Gravação e validação de cada tabela
    for i, (tabela, camada) in enumerate(saidas):
        gravar(camada, gpkg, tabela, i == 0)
        validar_tabela(gpkg, tabela, camada.featureCount(), None if tabela == "metadados" else epsg)
        logar(log, f"Tabela gravada e validada: {tabela} ({camada.featureCount()} registro(s))")

    del camada_imoveis, camada_env, camada_zi, camada_meta, saidas
    logar(log, "GeoPackage concluído.")

    # -------------------------------------------------------------------------
    # 10.4. PUBLICAÇÃO DA PASTA FINAL
    # -------------------------------------------------------------------------
    gc.collect()
    for tentativa in range(3):
        try:
            os.rename(pasta_temp, pasta_final)
            break
        except OSError:
            if tentativa == 2:
                mantida, pasta_temp = pasta_temp, None
                raise Exception(
                    "Os dados foram gravados, mas a pasta não pôde ser renomeada "
                    "(arquivo em uso).\n\n"
                    f"Pasta mantida: {mantida}\n\n"
                    "Feche programas que estejam usando a pasta e renomeie-a para:\n"
                    f"{os.path.basename(pasta_final)}"
                )
            time.sleep(1)
            gc.collect()
    pasta_temp = None

    if cfg["carregar"]:
        carregar_no_projeto(os.path.join(pasta_final, "dados", GPKG_ZI), nome_pacote, bool(faixas))

    # -------------------------------------------------------------------------
    # 10.5. RESULTADO
    # -------------------------------------------------------------------------
    print("\n" + "-" * 78)
    print("ZONA DE INTERESSE CONCLUÍDA")
    print(pasta_final)
    print(f"CRS: {crs_calc.authid()} | Imóveis: {len(validos)} | ZI: {numero_br(area_zi_ha, 4)} ha")
    print("-" * 78)
    QgsMessageLog.logMessage(f"Zona de interesse gerada: {pasta_final}", FERRAMENTA, Qgis.Success)
    QMessageBox.information(
        iface.mainWindow(), "Zona de interesse concluída",
        "Zona de interesse gerada e validada.\n\n"
        f"{pasta_final}\n\n"
        f"Arquivo: dados/{GPKG_ZI}\n"
        f"CRS: {crs_calc.authid()} - {crs_calc.description()}\n"
        f"Imóveis: {len(validos)}\n"
        f"Zona de interesse: {numero_br(area_zi_ha, 4)} ha\n\n"
        "As camadas originais não foram alteradas."
    )

except InterruptedError as e:
    print(str(e))
    QgsMessageLog.logMessage(str(e), FERRAMENTA, Qgis.Warning)

except Exception as e:
    print("\n" + "=" * 78 + "\nERRO NO MONTADOR DE BASE DA ZI\n" + "=" * 78)
    print(str(e))
    if pasta_temp and os.path.isdir(pasta_temp):
        try:
            shutil.rmtree(pasta_temp)
            print("Pasta temporária removida.")
        except Exception as erro_limpeza:
            print(f"Não foi possível remover a pasta temporária: {erro_limpeza}")
    QgsMessageLog.logMessage(str(e), FERRAMENTA, Qgis.Critical)
    QMessageBox.critical(
        iface.mainWindow(), "Erro na zona de interesse",
        f"Não foi possível concluir.\n\n{e}\n\nAs camadas originais não foram modificadas."
    )
