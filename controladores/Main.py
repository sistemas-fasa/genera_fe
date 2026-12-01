# coding=utf-8
from concurrent.futures import ThreadPoolExecutor
import os
import tempfile
import traceback
import logging
from datetime import datetime, timedelta

import peewee
from check_project import collect_diagnostic_results
from PyQt5.QtCore import QTimer
from PyQt5.QtGui import QColor
from PyQt5.QtWidgets import QApplication

from controladores.ConsultaPadronAfip import PadronAfip
from controladores.ContingenciaCAEA import (
    activar_modo_caea_para_maquinas,
    restaurar_modo_ws_para_empresa,
    resolver_alcance_maquinas_imprefiscal,
)
from controladores.ControladorBase import ControladorBase
from controladores.CAEAProgramado import solicitar_caea_si_corresponde
from controladores.EnvioEmailsPendientes import (
    enviar_email_en_hilo,
    encolar_email,
    reactivar_emails_retrasados,
)
from controladores.FCE import WsFECred
from controladores.FE import FEv1
from controladores.ImpresionComprobantes import ImpresionComprobantesController
from controladores.WSConstComp import WSConstComp
from libs.Utiles import (
    LeerIni,
    FechaMysql,
    DeCodifica,
    inicializar_y_capturar_excepciones,
    desencriptar,
    check_url,
)
from libs.Avisos import mostrar_error, traducir_excepcion
from libs.PanelDiagnostico import PanelDiagnostico
from libs.VistaStub import VistaStub
from modelos.CAEA import CAEA
from modelos.CUIT import CUIT
from modelos.CbteRelacionado import CbteRel
from modelos.Constataciones import Constatacion
from modelos.EmailsPendientes import EmailPendiente
from modelos.Encabezado import Encabezado
from modelos.IVA import IVA
from modelos.ImpresionComprobantes import Cabfact
from modelos.ModeloBase import ModeloBase
from modelos.Movi import Movi
from modelos.ParametrosSistema import ParamSist
from modelos.Respuestas import Respuesta
from modelos.Tributo import Tributo
from pyafipws import wsfev1
from vistas.Main import MainView


def _normalizar_texto_config(valor):
    if valor is None:
        return ""
    if isinstance(valor, bytes):
        return valor.decode("ascii", errors="ignore").strip()
    return str(valor).strip()


def _email_admin_notificaciones():
    return _normalizar_texto_config(
        LeerIni(clave="email_admin_notificaciones")
        or ParamSist.ObtenerParametro("EMAIL_ADMIN_NOTIFICACIONES")
    )


def _email_alerta_fe_to():
    return _normalizar_texto_config(
        LeerIni(clave="email_alerta_fe_to")
        or LeerIni(clave="to_address", key="email")
        or _email_admin_notificaciones()
    )


def _email_alerta_fe_from():
    return _normalizar_texto_config(
        LeerIni(clave="email_alerta_fe_from")
        or LeerIni(clave="from_address", key="email")
        or os.getenv("SMTP_FROM")
    )


def _wsfev1_url_prod():
    wsdl_prod = _normalizar_texto_config(LeerIni(clave="url_prod", key="WSFEv1"))
    if not wsdl_prod:
        raise RuntimeError("Falta configurar [WSFEv1] url_prod en sistema.ini")
    return wsdl_prod


def enviar_correo_alerta_operativa(
    to_address,
    from_address,
    subject,
    message,
    password_email=None,
    xml_request=None,
    xml_response=None,
):
    destinatario = _normalizar_texto_config(to_address)
    if not destinatario:
        logging.warning(
            "No se encolo alerta operativa por email: falta destinatario configurado"
        )
        return False

    adjuntos = []

    if xml_request:
        path_req = os.path.join(tempfile.gettempdir(), "xml_request_error.xml")
        try:
            with open(path_req, "wb") as f:
                f.write(
                    xml_request
                    if isinstance(xml_request, bytes)
                    else xml_request.encode("utf-8")
                )
            adjuntos.append(path_req)
        except Exception as e:
            logging.error("Error al guardar xml_request: %s", e)

    if xml_response:
        path_res = os.path.join(tempfile.gettempdir(), "xml_response_error.xml")
        try:
            with open(path_res, "wb") as f:
                f.write(
                    xml_response
                    if isinstance(xml_response, bytes)
                    else xml_response.encode("utf-8")
                )
            adjuntos.append(path_res)
        except Exception as e:
            logging.error("Error al guardar xml_response: %s", e)

    encolar_email(
        destinatario=destinatario,
        asunto=subject,
        cuerpo_texto=message,
        adjunto_ruta=",".join(adjuntos) if adjuntos else None,
        quien_envia=_normalizar_texto_config(from_address) or None,
    )
    return True


def _normalizar_estado_grilla(estado="", mensaje=""):
    estado_normalizado = _normalizar_texto_config(estado).upper()
    mensaje_normalizado = _normalizar_texto_config(mensaje).upper()

    if estado_normalizado in ("A", "AUTORIZADO", "OK"):
        return "Autorizado"
    if estado_normalizado in ("O", "OBSERVADO", "OBSERVADA", "REINTENTO"):
        return "Observado / reintento"
    if estado_normalizado in ("R", "RECHAZADO", "RECHAZADA"):
        return "Rechazado"
    if estado_normalizado in ("E", "ERROR") or mensaje_normalizado.startswith("ERROR"):
        return "Error"
    return "Pendiente"


def _color_estado_grilla(estado="", mensaje=""):
    estado_normalizado = _normalizar_estado_grilla(estado, mensaje)
    if estado_normalizado == "Autorizado":
        return QColor(221, 244, 223)
    if estado_normalizado == "Observado / reintento":
        return QColor(255, 242, 204)
    if estado_normalizado in ("Rechazado", "Error"):
        return QColor(255, 218, 214)
    return QColor(232, 234, 237)


def _formatea_fecha_grilla(valor):
    if not valor:
        return ""
    if isinstance(valor, datetime):
        return valor.strftime("%d/%m/%Y")
    if hasattr(valor, "strftime"):
        return valor.strftime("%d/%m/%Y")
    texto = _normalizar_texto_config(valor)
    if len(texto) == 8 and texto.isdigit():
        return "{}/{}/{}".format(texto[6:8], texto[4:6], texto[:4])
    return texto


def _item_grilla_comprobante(
    punto_vta="",
    tipo="",
    numero="",
    codigo_aut="",
    vencimiento="",
    mensaje="",
    estado="",
    hora=None,
):
    estado_visible = _normalizar_estado_grilla(estado, mensaje)
    hora_visible = hora or datetime.now()
    if isinstance(hora_visible, datetime):
        hora_visible = hora_visible.strftime("%H:%M:%S")

    return [
        _normalizar_texto_config(hora_visible),
        estado_visible,
        _normalizar_texto_config(punto_vta),
        _normalizar_texto_config(tipo),
        _normalizar_texto_config(numero),
        _normalizar_texto_config(codigo_aut),
        _formatea_fecha_grilla(vencimiento),
        _normalizar_texto_config(mensaje),
    ]


def _escribir_xml(ruta, contenido):
    """Graba un XML de pyafipws tolerando str o bytes.

    No son del mismo tipo: con el CAEA, xml_request llega str y xml_response
    bytes. Abrir los dos en "wb" hacia TypeError al escribir el request y
    abortaba el comprobante entero antes de registrar el resultado.
    """
    if isinstance(contenido, bytes):
        with open(ruta, "wb") as f:
            f.write(contenido)
    else:
        with open(ruta, "w", encoding="utf-8") as f:
            f.write(contenido or "")


class MainController(ControladorBase):
    lProcesa = True
    cae = ""
    vencecae = ""
    errmsg = ""
    resultado = ""
    motivoobs = ""
    comprobante = ""
    xml_response = ""
    xml_request = ""
    grabaxml = False
    cuit = LeerIni(clave="cuit", key="WSFEv1")
    NOTAS_CREDITO_DEBITO = ["003", "008", "013", "002", "007", "012", "202", "203"]
    afip_disponible = None
    afip_estados = None
    afip_ultima_verificacion = None
    afip_intervalo_verificacion = timedelta(minutes=2)
    # La ventana para pedir la quincena siguiente se abre con la app ya
    # corriendo: ademas del chequeo del arranque hay que reverificar cada tanto.
    INTERVALO_VERIFICACION_CAEA_MINUTOS_DEFAULT = 10
    # El ciclo de procesamiento corre cada 500ms: sin este tope, la ausencia de
    # CAEA mandaria una alerta por ciclo.
    INTERVALO_ALERTA_CAEA_AUSENTE = timedelta(hours=1)
    # Si AFIP no responde al informar por CAEA, se espera antes de reintentar.
    # El ciclo corre cada 500ms y cada intento abre conexión con AFIP.
    INTERVALO_REINTENTO_CAEA_SIN_RESPUESTA = timedelta(minutes=2)

    def __init__(self, view=None, modo_servicio=False):
        self.modo_servicio = modo_servicio
        if modo_servicio:
            # Worker del rendido: reutiliza CreaFE sin timers, sin segunda
            # MainView y sin mail de arranque. No se llama a super().__init__()
            # porque ControladorBase crea un VistaBase (QDialog) y eso no se
            # puede hacer en un hilo que no es el de la GUI.
            self.view = view or VistaStub()
        else:
            super(MainController, self).__init__()
            self.view = view or MainView()
        self.lProcesa = False
        self._procesando_ciclo = False
        self._caea_ausente_alertado_en = None
        self.model = ModeloBase()
        self.model.getDb()
        # Graba xmlrequest.xml y xmlresponse.xml del ultimo comprobante para
        # poder depurar contra AFIP. Queda en disco, no se guarda en la base.
        self.grabaxml = True
        if modo_servicio:
            return
        self.view.initUi()
        self._procesamiento_timer = QTimer(self.view)
        self._procesamiento_timer.setInterval(500)
        self._procesamiento_timer.timeout.connect(self._ejecutar_ciclo_procesamiento)
        self.conectarWidgets()
        QTimer.singleShot(1000, self._verificar_caea_programado)
        self._caea_timer = QTimer(self.view)
        self._caea_timer.setInterval(self._intervalo_verificacion_caea_ms())
        self._caea_timer.timeout.connect(self._verificar_caea_programado)
        self._caea_timer.start()
        self._actualizar_estado_operativo_afip()
        self._actualizar_estado_operativo_emails()
        self.afip_intervalo_verificacion = self._leer_intervalo_verificacion_afip()
        self._email_executor = ThreadPoolExecutor(max_workers=5)
        self._email_futures = {}
        destinatario, cc = self._destinatarios_alerta_afip()
        logging.info(
            "Monitor AFIP inicializado - intervalo de verificacion: %s minuto(s)",
            int(self.afip_intervalo_verificacion.total_seconds() // 60),
        )
        logging.info(
            "Monitor AFIP destinatarios - to: %s | cc: %s", destinatario, cc or "sin cc"
        )
        if self._debe_notificar_arranque_afip():
            self._notificar_arranque_monitor_afip(destinatario, cc)
        else:
            logging.info(
                "Monitor AFIP arranque - notificacion por email deshabilitada por configuracion"
            )

    def _verificar_caea_programado(self):
        try:
            solicitar_caea_si_corresponde(empresa_id=1)
        except Exception:
            logging.exception(
                "No se pudo verificar/solicitar CAEA programado al iniciar"
            )

    def _maquinas_imprefiscal_contingencia(self):
        return resolver_alcance_maquinas_imprefiscal(
            valor_maquinas=_normalizar_texto_config(
                LeerIni(clave="maquinas_imprefiscal")
                or ParamSist.ObtenerParametro("MAQUINAS_IMPREFISCAL")
                or os.getenv("MAQUINAS_IMPREFISCAL")
            ),
            valor_legacy=_normalizar_texto_config(
                LeerIni(clave="maquina_imprefiscal")
                or ParamSist.ObtenerParametro("MAQUINA_IMPREFISCAL")
                or os.getenv("MAQUINA_IMPREFISCAL")
            ),
        )

    def _empresa_imprefiscal_contingencia(self):
        valor = _normalizar_texto_config(
            LeerIni(clave="empresa_imprefiscal")
            or ParamSist.ObtenerParametro("EMPRESA_IMPREFISCAL")
        )
        try:
            return int(valor) if valor else 1
        except (TypeError, ValueError):
            logging.warning(
                "EMPRESA_IMPREFISCAL invalida: %s. Se usa empresa 1.", valor
            )
            return 1

    def _sincronizar_contingencia_caea(self, afip_disponible):
        empresa_id = self._empresa_imprefiscal_contingencia()
        maquinas = self._maquinas_imprefiscal_contingencia()
        try:
            if afip_disponible:
                restaurar_modo_ws_para_empresa(empresa_id)
            else:
                activar_modo_caea_para_maquinas(
                    empresa_id=empresa_id,
                    maquinas=maquinas,
                    motivo="AFIP no disponible segun FEDummy",
                )
        except Exception:
            logging.exception(
                "No se pudo sincronizar contingencia CAEA para imprefiscal"
            )

    def _intervalo_verificacion_caea_ms(self):
        valor_ini = LeerIni(clave="caea_intervalo_verificacion_minutos")
        try:
            minutos = (
                int(valor_ini)
                if valor_ini
                else self.INTERVALO_VERIFICACION_CAEA_MINUTOS_DEFAULT
            )
            if minutos < 1:
                minutos = 1
        except (TypeError, ValueError):
            minutos = self.INTERVALO_VERIFICACION_CAEA_MINUTOS_DEFAULT
        return minutos * 60 * 1000

    def _leer_intervalo_verificacion_afip(self):
        valor_ini = LeerIni(clave="afip_intervalo_verificacion_minutos")
        try:
            minutos = int(valor_ini) if valor_ini else 2
            if minutos < 1:
                minutos = 1
        except (TypeError, ValueError):
            minutos = 2
        return timedelta(minutes=minutos)

    def _destinatarios_alerta_afip(self):
        destinatario = _normalizar_texto_config(
            LeerIni(clave="afip_alerta_to") or _email_admin_notificaciones()
        )
        cc = _normalizar_texto_config(LeerIni(clave="afip_alerta_cc"))
        return destinatario, cc

    def _debe_notificar_arranque_afip(self):
        valor = (LeerIni(clave="afip_notificar_arranque") or "S").strip().upper()
        return valor == "S"

    def _notificar_arranque_monitor_afip(self, destinatario, cc):
        if not destinatario:
            logging.warning(
                "Monitor AFIP arranque - no se envia email porque falta destinatario configurado"
            )
            return

        momento = datetime.now().strftime("%d/%m/%Y %H:%M:%S")
        asunto = "Monitor AFIP iniciado"
        mensaje = (
            "Se inicio el monitor de estado de servicios AFIP.\n\n"
            "Fecha/Hora: {}\n"
            "Intervalo de verificacion: {} minuto(s)\n\n"
            "Este aviso se envia automaticamente al iniciar el sistema."
        ).format(momento, int(self.afip_intervalo_verificacion.total_seconds() // 60))

        encolar_email(
            destinatario=destinatario, asunto=asunto, cuerpo_texto=mensaje, cc=cc
        )

    def conectarWidgets(self):
        self.view.btnCerrar.clicked.connect(self.Cerrar)
        self.view.btnIniciar.clicked.connect(self.GeneraFE)
        self.view.btnPausar.clicked.connect(self.PausarProcesamiento)
        self.view.btnToggleEmails.clicked.connect(self.ToggleEnvioEmails)
        self.view.btnDiagnostico.clicked.connect(self.AbrirDiagnostico)
        self.view.btnRendirCAEA.clicked.connect(self.AbrirRendirCAEA)
        self._actualizar_boton_emails()

    def AbrirDiagnostico(self):
        panel = PanelDiagnostico(collect_diagnostic_results(), parent=self.view)
        panel.exec_()

    def AbrirRendirCAEA(self):
        # Import perezoso: InformaCAEA importa Main, asi que hacerlo arriba
        # daria un ciclo de imports.
        from controladores.InformaCAEA import InformaCAEAController

        dialogo = InformaCAEAController(controlador=self)
        dialogo.exec_()

    def _envio_emails_activo(self):
        return (
            ParamSist.ObtenerParametro("ENVIO_EMAILS_ACTIVO", "S").strip().upper()
            != "N"
        )

    def _actualizar_boton_emails(self):
        activo = self._envio_emails_activo()
        if activo:
            self.view.btnToggleEmails.setText("Emails: ACTIVO")
            self.view.btnToggleEmails.setStyleSheet("")
        else:
            self.view.btnToggleEmails.setText("Emails: PAUSADO")
            self.view.btnToggleEmails.setStyleSheet(
                "background-color: #e67e22; color: white;"
            )

    def _formatear_fecha_hora_estado(self, fecha):
        if not fecha:
            return "N/D"
        try:
            return fecha.strftime("%d/%m/%Y %H:%M:%S")
        except AttributeError:
            return str(fecha)

    def _actualizar_estado_operativo_afip(self):
        estados = self.afip_estados or {}
        disponible = self.afip_disponible

        if disponible is None:
            estado_texto = "AFIP: Sin verificar"
            color = "#7f8c8d"
            mensaje = ""
        elif disponible:
            estado_texto = "AFIP: Disponible"
            color = "#1e8449"
            mensaje = ""
        else:
            estado_texto = "AFIP: No disponible"
            color = "#c0392b"
            mensaje = "AFIP caido: se reintentara y se usara CAEA cuando corresponda."

        self.view.lblAfipEstado.setText(estado_texto)
        self.view.lblAfipEstado.setStyleSheet(
            "color: {}; font-weight: bold;".format(color)
        )
        self.view.lblAfipAppServer.setText(
            "AppServer: {}".format(estados.get("AppServer") or "N/D")
        )
        self.view.lblAfipDbServer.setText(
            "DbServer: {}".format(estados.get("DbServer") or "N/D")
        )
        self.view.lblAfipAuthServer.setText(
            "AuthServer: {}".format(estados.get("AuthServer") or "N/D")
        )
        self.view.lblAfipUltimaVerificacion.setText(
            "Ultima verificacion: {}".format(
                self._formatear_fecha_hora_estado(self.afip_ultima_verificacion)
            )
        )
        self.view.lblAfipMensaje.setText(mensaje)
        self.view.lblAfipMensaje.setStyleSheet(
            "color: #c0392b; font-weight: bold;" if mensaje else ""
        )

    def _resumen_estado_emails(self):
        resumen = {"pendientes": 0, "retrasados": 0, "fallidos": 0, "ultimo_error": ""}
        try:
            resumen["pendientes"] = (
                EmailPendiente.select()
                .where(EmailPendiente.estado == "pendiente")
                .count()
            )
            resumen["retrasados"] = (
                EmailPendiente.select()
                .where(EmailPendiente.estado == "retrasado")
                .count()
            )
            resumen["fallidos"] = (
                EmailPendiente.select()
                .where(EmailPendiente.estado == "fallido")
                .count()
            )
            ultimo_con_error = (
                EmailPendiente.select()
                .where(
                    (EmailPendiente.ultimo_error.is_null(False))
                    & (EmailPendiente.ultimo_error != "")
                )
                .order_by(EmailPendiente.id.desc())
                .first()
            )
            if ultimo_con_error:
                resumen["ultimo_error"] = (
                    ultimo_con_error.ultimo_error or ""
                ).splitlines()[0][:180]
        except Exception:
            logging.exception("No se pudo consultar el estado operativo de emails")
            resumen["ultimo_error"] = "No se pudo consultar la cola de emails"
        return resumen

    def _actualizar_estado_operativo_emails(self):
        activo = self._envio_emails_activo()
        resumen = self._resumen_estado_emails()

        if activo:
            self.view.lblEmailsEstado.setText("Emails: Activo")
            self.view.lblEmailsEstado.setStyleSheet(
                "color: #1e8449; font-weight: bold;"
            )
        else:
            self.view.lblEmailsEstado.setText("Emails: Pausado")
            self.view.lblEmailsEstado.setStyleSheet(
                "color: #e67e22; font-weight: bold;"
            )

        self.view.lblEmailsPendientes.setText(
            "Pendientes: {}".format(resumen["pendientes"])
        )
        self.view.lblEmailsRetrasados.setText(
            "Retrasados: {}".format(resumen["retrasados"])
        )
        self.view.lblEmailsFallidos.setText("Fallidos: {}".format(resumen["fallidos"]))

        mensaje = ""
        if resumen["fallidos"]:
            mensaje = "Hay emails fallidos. Ultimo error: {}".format(
                resumen["ultimo_error"] or "ver detalle en cola"
            )
        elif resumen["ultimo_error"] and (
            "smtp" in resumen["ultimo_error"].lower()
            or "servidor" in resumen["ultimo_error"].lower()
        ):
            mensaje = "Alerta SMTP: {}".format(resumen["ultimo_error"])
        elif not activo:
            mensaje = "Envio de emails pausado: los pendientes se acumularan."

        self.view.lblEmailsMensaje.setText(mensaje)
        self.view.lblEmailsMensaje.setStyleSheet(
            "color: #c0392b; font-weight: bold;" if mensaje else ""
        )

    def ToggleEnvioEmails(self):
        activo = self._envio_emails_activo()
        nuevo_valor = "N" if activo else "S"
        ParamSist.GuardarParametro("ENVIO_EMAILS_ACTIVO", nuevo_valor)
        self._actualizar_boton_emails()
        self._actualizar_estado_operativo_emails()
        if nuevo_valor == "S":
            logging.info(
                "✅ Envío de emails activado - se procesarán los correos pendientes"
            )
        else:
            logging.info(
                "⏸️ Envío de emails pausado - los correos se acumularán en estado 'pendiente'"
            )

    def Cerrar(self):
        self.lProcesa = False
        if self._procesamiento_timer.isActive():
            self._procesamiento_timer.stop()
        try:
            self._email_executor.shutdown(wait=False, cancel_futures=True)
        except Exception:
            logging.exception("Error cerrando executor de emails")
        QApplication.exit(1)

    @inicializar_y_capturar_excepciones
    def GeneraFE(self, *args, **kwargs):
        if self._procesamiento_timer.isActive():
            return

        self.lProcesa = True
        self.view.btnIniciar.setEnabled(False)
        self.view.btnPausar.setEnabled(True)
        self.view.btnPausar.setText("Pausar")
        self.view.lblProcesamiento.setText("Procesamiento iniciado")
        self._procesamiento_timer.start()
        QTimer.singleShot(0, self._ejecutar_ciclo_procesamiento)

    def PausarProcesamiento(self):
        if self._procesamiento_timer.isActive():
            self.lProcesa = False
            self._procesamiento_timer.stop()
            self.view.btnIniciar.setEnabled(True)
            self.view.btnPausar.setText("Reanudar")
            self.view.lblProcesamiento.setText("Procesamiento pausado")
            return

        self.GeneraFE()

    @inicializar_y_capturar_excepciones
    def _ejecutar_ciclo_procesamiento(self):
        if not self.lProcesa or self._procesando_ciclo:
            return

        self._procesando_ciclo = True
        # hay_internet = check_url('http://www.google.com.ar')
        # hay_internet = True
        try:
            afip_online = self.VerificarEstadoAFIP()
            if afip_online:
                self.GeneraCAE()  # si tenemos internet obtenemos CAE
            else:
                self.view.lblProcesamiento.setText(
                    "AFIP no disponible. Reintentando..."
                )
            self.ImpresionFactura()
            self.GeneraCAEA()  # en caso de que no haya internet usamos el CAEA
            # self.Constatacion()
            # self.ObtieneDatosCUIT()
            self.EnviaCorreos()
        except Exception as e:
            logging.exception("Error procesando ciclo principal")
            self.lProcesa = False
            if self._procesamiento_timer.isActive():
                self._procesamiento_timer.stop()
            self.view.btnIniciar.setEnabled(True)
            self.view.btnPausar.setEnabled(False)
            self.view.lblProcesamiento.setText("Procesamiento detenido por error")
            mostrar_error("Error", traducir_excepcion(e), detalle_tecnico=e)
        finally:
            self._actualizar_estado_operativo_afip()
            self._actualizar_estado_operativo_emails()
            self._procesando_ciclo = False

    def _estado_dummy_afip(self):
        estados = {"AppServer": "", "DbServer": "", "AuthServer": ""}

        try:
            wsfe = FEv1()
            if LeerIni(clave="homo") == "S":
                ok = wsfe.Conectar("")
            else:
                ok = wsfe.Conectar("", _wsfev1_url_prod())

            if not ok:
                logging.warning(
                    "No se pudo conectar a WSFEv1 para FEDummy: %s", wsfe.Excepcion
                )
                return False, estados

            ok_dummy = wsfe.Dummy()
            estados["AppServer"] = (wsfe.AppServerStatus or "").upper()
            estados["DbServer"] = (wsfe.DbServerStatus or "").upper()
            estados["AuthServer"] = (wsfe.AuthServerStatus or "").upper()

            disponible = bool(ok_dummy) and all(
                valor == "OK" for valor in estados.values()
            )
            return disponible, estados
        except Exception as e:
            logging.warning("Error verificando FEDummy AFIP: %s", e)
            return False, estados

    def _notificar_estado_afip(self, disponible, estados=None, estados_anteriores=None):
        destinatario, cc = self._destinatarios_alerta_afip()
        if not destinatario:
            logging.warning(
                "Monitor AFIP estado - no se envia email porque falta destinatario configurado"
            )
            return

        momento = datetime.now().strftime("%d/%m/%Y %H:%M:%S")
        estados = estados or {}
        estados_anteriores = estados_anteriores or {}
        detalle_estados = ("AppServer: {}\nDbServer: {}\nAuthServer: {}").format(
            estados.get("AppServer", "N/D"),
            estados.get("DbServer", "N/D"),
            estados.get("AuthServer", "N/D"),
        )
        detalle_estados_anteriores = (
            "AppServer: {}\nDbServer: {}\nAuthServer: {}"
        ).format(
            estados_anteriores.get("AppServer", "N/D"),
            estados_anteriores.get("DbServer", "N/D"),
            estados_anteriores.get("AuthServer", "N/D"),
        )

        if disponible:
            asunto = "AFIP recuperado - servicios en linea"
            mensaje = (
                "Se detecto cambio de estado en servicios AFIP (FEDummy).\n\n"
                "Fecha/Hora: {}\n"
                "Estado anterior:\n{}\n\n"
                "Estado de servidores:\n{}\n\n"
                "Este aviso se envia automaticamente ante cambio de estado."
            ).format(momento, detalle_estados_anteriores, detalle_estados)
        else:
            asunto = "ALERTA: AFIP fuera de linea"
            mensaje = (
                "Se detecto cambio de estado en servicios AFIP (FEDummy).\n\n"
                "Fecha/Hora: {}\n"
                "Estado anterior:\n{}\n\n"
                "Estado de servidores:\n{}\n\n"
                "Este aviso se envia automaticamente ante cambio de estado."
            ).format(momento, detalle_estados_anteriores, detalle_estados)

        encolar_email(
            destinatario=destinatario, asunto=asunto, cuerpo_texto=mensaje, cc=cc
        )

    def VerificarEstadoAFIP(self):
        ahora = datetime.now()
        if (
            self.afip_ultima_verificacion
            and (ahora - self.afip_ultima_verificacion)
            < self.afip_intervalo_verificacion
        ):
            self._actualizar_estado_operativo_afip()
            return self.afip_disponible if self.afip_disponible is not None else True

        disponible, estados = self._estado_dummy_afip()
        logging.info(
            "AFIP FEDummy estado - AppServer: %s | DbServer: %s | AuthServer: %s | disponible: %s",
            estados.get("AppServer", "N/D"),
            estados.get("DbServer", "N/D"),
            estados.get("AuthServer", "N/D"),
            "SI" if disponible else "NO",
        )

        estados_anteriores = self.afip_estados
        hubo_cambio_estados = (
            estados_anteriores is not None and estados != estados_anteriores
        )
        if hubo_cambio_estados:
            logging.warning(
                "Cambio detectado en estado AFIP - anterior: %s | nuevo: %s",
                estados_anteriores,
                estados,
            )
            self._notificar_estado_afip(
                disponible=disponible,
                estados=estados,
                estados_anteriores=estados_anteriores,
            )

        self.afip_estados = estados
        self.afip_disponible = disponible
        self._sincronizar_contingencia_caea(disponible)

        self.afip_ultima_verificacion = ahora
        self._actualizar_estado_operativo_afip()
        return self.afip_disponible if self.afip_disponible is not None else True

    def CreaFE(self, d, caea=None):
        ok = True
        cbterel = None
        wsfev1 = FEv1()
        wsfev1.cuit_emisor = _normalizar_texto_config(d.empresa.cuit)
        # Fail-fast: el CUIT emisor sale de fe.empresas.cuit. Si en
        # produccion (homo=N) llega el CUIT de homologacion, frenar aca con
        # mensaje claro en vez de un SoapFault críptico de ARCA.
        from controladores.FE import _cuit_para_afip

        _cuit_para_afip(wsfev1.cuit_emisor)
        self.cuit = wsfev1.cuit_emisor
        if LeerIni(clave="homo") == "N":  # produccion
            # wsfev1.cert_prod = d.empresa.crt.strip().encode('ascii')
            # wsfev1.privatekey_prod = d.empresa.key.strip().encode('ascii')
            wsfev1.cert_prod = d.empresa.crt.strip()
            wsfev1.privatekey_prod = d.empresa.key.strip()

        wsfev1.empresa = d.empresa.codigo
        ta = wsfev1.Autenticar()
        # Setear tocken y sign de autorizacion(ticket de accesso, pasos previos)
        wsfev1.SetTicketAcceso(ta)
        # Conectar al Servicio Web de Facturacion
        if LeerIni(clave="homo") == "S":
            wsfev1.Cuit = _normalizar_texto_config(
                LeerIni(clave="afip_cuit_homologacion") or wsfev1.cuit_emisor
            )
            ok = wsfev1.Conectar("")  # Homologacion
        else:
            wsfev1.Cuit = _normalizar_texto_config(
                self.cuit
            )  # CUIT del emisor (debe estar registrado en la AFIP)
            ok = wsfev1.Conectar("", _wsfev1_url_prod())

        concepto = d.concepto
        tipo_doc = d.tipodoc
        punto_vta = d.puntovta
        # if d.empresa.emitefce: #si emite FCE controla el monto obligado
        #     obligado, minimo = WsFECred().ConsultarMontoObligado(d.nrodoc, self.cuit)
        #     if obligado and minimo < d.imptotal:
        #         tipo_cbte = str(int(d.tipocbte) + 200).zfill(3)
        #     else:
        #         tipo_cbte = d.tipocbte
        # else:
        #     tipo_cbte = d.tipocbte
        # el tipo de comprobante lo tiene que guardar correctamente el sistema que pide la generacion
        tipo_cbte = d.tipocbte
        nro_doc = d.nrodoc
        ultimo = wsfev1.UltimoComprobante(tipo=tipo_cbte, ptovta=punto_vta)
        if ultimo in (None, ""):
            detalle = wsfev1.Excepcion or wsfev1.ErrMsg or "respuesta sin número de comprobante"
            raise RuntimeError(f"No se pudo consultar el último comprobante en ARCA: {detalle.strip()}")
        cbt_desde = int(ultimo) + 1
        cbt_hasta = cbt_desde
        imp_total = str(round(d.imptotal, 2))
        imp_tot_conc = "0.00"
        imp_neto = str(round(d.impneto, 2))
        imp_iva = str(round(d.impiva, 2))
        imp_trib = str(round(d.imptrib, 2))
        impto_liq_rni = "0.00"
        imp_op_ex = str(round(d.impopex, 2))
        # fecha_cbte_str: YYYYMMDD string for AFIP; fecha_cbte_date: date object for comparisons
        fecha_cbte = FechaMysql(d.fechacbte)
        fecha_cbte_date = d.fechacbte
        # Fechas del periodo del servicio facturado (solo si concepto > 1)
        if concepto in [wsfev1.SERVICIOS, wsfev1.PRODUCTOYSERVICIOS]:
            fecha_serv_desde = fecha_cbte
            fecha_serv_hasta = fecha_cbte
            fecha_venc_pago = fecha_cbte
        else:
            fecha_serv_desde = ""
            fecha_serv_hasta = ""
            fecha_venc_pago = ""

        if int(tipo_cbte) in [201]:
            if fecha_cbte_date < datetime.today().date():
                fecha_venc_pago = FechaMysql(datetime.today().date())
            else:
                fecha_venc_pago = fecha_cbte

        moneda_id = "PES"
        moneda_ctz = "1.000"

        condicion_iva_receptor = d.condicion_iva_receptor_id

        # Llamo al WebService de Autorizacion para obtener el CAE
        wsfev1.CrearFactura(
            concepto,
            tipo_doc,
            nro_doc,
            tipo_cbte,
            punto_vta,
            cbt_desde,
            cbt_hasta,
            imp_total,
            imp_tot_conc,
            imp_neto,
            imp_iva,
            imp_trib,
            imp_op_ex,
            fecha_cbte,
            fecha_venc_pago,
            fecha_serv_desde,
            fecha_serv_hasta,
            moneda_id,
            moneda_ctz,
            condicion_iva_receptor_id=condicion_iva_receptor,
        )

        # tributo = Tributo.select().where(Tributo.nrocontrol == d.nrocontrol)
        tributo = Tributo.select().where(Tributo.nrelacion == d.nrelacion)
        for t in tributo:
            idimp = t.tributoid
            detalle = t.descripcion
            base_imp = round(t.baseimp, 2)
            alicuota = round(t.alic, 2)
            importe = str(round(t.importe, 2))
            wsfev1.AgregarTributo(
                tributo_id=idimp,
                desc=detalle,
                base_imp=base_imp,
                alic=alicuota,
                importe=importe,
            )

        # iva = IVA.select().where(IVA.nrocontrol == d.nrocontrol)
        iva = IVA.select().where(IVA.nrelacion == d.nrelacion)
        for i in iva:
            id = i.ivaid
            base_imp = round(i.baseimp, 2)
            iva = round(i.importe, 2)
            wsfev1.AgregarIva(id, base_imp, iva)

        # cbterel = CbteRel.select().where(CbteRel.nrocontrol == d.nrocontrol)
        cbterel = CbteRel.select().where(CbteRel.nrelacion == d.nrelacion)
        # Los puntos de venta 0010, 0001 y 0004 estan dados de baja y ya no
        # emiten, asi que no se avisa periodo para ellos: solo comprobante
        # asociado. Tampoco se avisa periodo cuando una NC/ND no tiene
        # comprobante relacionado.
        for c in cbterel:
            tipo = c.tipocbte
            pto_vta = c.ptovta
            nro = c.nrocbte
            try:
                movi = Movi.get(
                    Movi.tipocomp == tipo, Movi.comp == "{}{}".format(pto_vta, nro)
                )
                fecha_cbte_rel = FechaMysql(movi.fecha)
            except peewee.DoesNotExist:
                fecha_cbte_rel = FechaMysql()
            if int(tipo_cbte) in [202, 203]:
                wsfev1.AgregarCmpAsoc(
                    tipo, pto_vta, nro, fecha=fecha_cbte_rel, cuit=int(self.cuit)
                )
            else:
                wsfev1.AgregarCmpAsoc(tipo, pto_vta, nro, fecha=fecha_cbte_rel)

        if int(tipo_cbte) in [201]:
            # ➕ Agregar el opcional RG (ID 27)
            # Valores válidos: "SCA" o "ADC"
            tipo_opcion = "SCA"  # Sistema de circulacion abierto
            # tipo_opcion = "ADC"  # Agente de deposito colectivo

            # debe tener cargado esos datos si no rechaza
            wsfev1.AgregarOpcional(2101, d.empresa.cbufce)  # CBU
            wsfev1.AgregarOpcional(2102, d.empresa.aliasfce)  # alias

            wsfev1.AgregarOpcional(
                opcional_id=27,  # ID obligatorio para FCE tipo Factura
                valor=tipo_opcion,  # "SCA" o "ADC"
            )

        if caea:
            wsfev1.EstablecerCampoFactura("caea", d.cae)
            # ARCA exige la fecha/hora en que se genero el comprobante para los
            # ptovta de contingencia CAEA; sin esto rechaza con el codigo 1440.
            #
            # OJO: la app no guarda esa hora en ningun lado. Solo tiene
            # fechacbte (date) y vencecae (date). Se arma con el momento
            #del rindado, asi que NO ordena cronologicamente los comprobantes
            #de una misma tanda. Para ordenar bien haria falta que la
            #impresora fiscal lo capture al emitir.
            wsfev1.EstablecerCampoFactura(
                "fecha_hs_gen", datetime.now().strftime("%Y%m%d%H%M%S")
            )
            cae = wsfev1.CAEARegInformativo()
            # logging.warning(wsfev1.xml_request, wsfev1.xml_response)
            if self.grabaxml:
                _escribir_xml("xmlrequest.xml", wsfev1.xml_request)
                _escribir_xml("xmlresponse.xml", wsfev1.xml_response)
                respuesta = Respuesta()
                respuesta.nrelacion = d.nrelacion
                respuesta.xmlrequest = wsfev1.xml_request
                respuesta.xmlresponse = wsfev1.xml_response
                respuesta.error = wsfev1.ErrMsg
                respuesta.save()

            self.xml_response = wsfev1.xml_response
            self.xml_request = wsfev1.xml_request
        else:
            # SolicitoCAE:
            cae = wsfev1.CAESolicitar()
            self.xml_response = wsfev1.xml_response
            self.xml_request = wsfev1.xml_request
            respuesta = Respuesta()
            respuesta.nrelacion = d.nrelacion
            respuesta.xmlrequest = wsfev1.xml_request
            respuesta.xmlresponse = wsfev1.xml_response
            respuesta.error = wsfev1.ErrMsg
            respuesta.save()

        self.resultado = wsfev1.Resultado or ""
        if wsfev1.ErrMsg:
            # Ventanas.showAlert("Sistema", "ERROR {}".format(wsfev1.ErrMsg))
            self.resultado = "E"
            self.errmsg = f"{wsfev1.ErrMsg} - {wsfev1.Obs}"
            self.xml_response = wsfev1.xml_response
            self.xml_request = wsfev1.xml_request
            ok = False
            item = _item_grilla_comprobante(
                punto_vta=punto_vta,
                tipo=tipo_cbte,
                numero=cbt_desde,
                mensaje=f"{wsfev1.ErrMsg} - {wsfev1.Obs}",
                estado="E",
            )
        else:
            if wsfev1.Resultado == "R":
                # Ventanas.showAlert("Sistema", "Motivo de rechazo {}".format(wsfev1.Obs))
                self.xml_response = wsfev1.xml_response
                self.xml_request = wsfev1.xml_request
                self.motivoobs = wsfev1.Obs
                item = _item_grilla_comprobante(
                    punto_vta=punto_vta,
                    tipo=tipo_cbte,
                    numero=cbt_desde,
                    mensaje=wsfev1.Obs,
                    estado="R",
                )
                ok = False
            else:
                self.cae = cae
                self.vencecae = wsfev1.Vencimiento
                self.comprobante = cbt_desde
                item = _item_grilla_comprobante(
                    punto_vta=punto_vta,
                    tipo=tipo_cbte,
                    numero=str(cbt_desde).zfill(8),
                    codigo_aut=cae,
                    vencimiento=wsfev1.Vencimiento,
                    estado=wsfev1.Resultado,
                )
                print("Vencimiento cae {}".format(wsfev1.Vencimiento))

        if self.view.gridFacturas.rowCount() > 10:
            self.view.gridFacturas.removeRow(0)

        self.view.gridFacturas.AgregaItem(
            items=item, backgroundColor=_color_estado_grilla(item[1], item[7])
        )
        return ok

    def GeneraCAE(self):
        data = Encabezado.select().where(
            Encabezado.resultado == "",
            Encabezado.listo == True,
            Encabezado.tipows == "WS",
        )
        total = data.count() or 1
        i = 1.0
        to_address = _email_alerta_fe_to()
        from_email = _email_alerta_fe_from()
        if LeerIni(clave="password_email", key="email"):
            password_email = desencriptar(
                LeerIni(clave="password_email", key="email"), LeerIni("key")
            )
        else:
            password_email = os.getenv("FASA_ERROR_EMAIL_PASSWORD") or os.getenv(
                "SMTP_PASSWORD", ""
            )

        for d in data:
            try:
                self.view.lblProcesamiento.setText(
                    "Procesando comprobante {} de {}".format(i, total)
                )
                self.view.avance.actualizar(i / total * 100)
                ok = self.CreaFE(d)
                if ok:
                    d.cae = self.cae
                    d.resultado = self.resultado
                    d.cbtenro = str(self.comprobante).zfill(8)
                    d.vencecae = datetime.strptime(self.vencecae, "%Y%m%d")
                else:
                    d.resultado = self.resultado if self.resultado else "E"
                    d.errmsg = self.errmsg
                    d.motivoobs = self.motivoobs
                    d.vencecae = datetime.today()
                    xml_req = self.xml_request or ""
                    xml_res = self.xml_response or ""
                    d.errorprog = "XML_REQUEST:\n{}\n\nXML_RESPONSE:\n{}".format(
                        xml_req, xml_res
                    )
                    logging.error(
                        "Error FE: resultado=%s errmsg=%s motivoobs=%s",
                        d.resultado,
                        self.errmsg,
                        self.motivoobs,
                    )
                    if xml_req:
                        logging.error("XML_REQUEST: %s", xml_req[:500])
                    if xml_res:
                        logging.error("XML_RESPONSE: %s", xml_res[:500])
                    if LeerIni(clave="homo") == "N":
                        enviar_correo_alerta_operativa(
                            to_address=to_address,
                            from_address=from_email,
                            subject="Error al generar FE",
                            message="Error: {} {}".format(
                                DeCodifica(self.errmsg), DeCodifica(self.motivoobs)
                            ),
                            password_email=password_email,
                            xml_request=self.xml_request,
                            xml_response=self.xml_response,
                        )
                d.save()
                i += 1
            except Exception as e:
                d.resultado = "E"
                d.errmsg = "Error: {}".format(e)
                d.vencecae = datetime.today()
                xml_req = getattr(self, "xml_request", None) or ""
                xml_res = getattr(self, "xml_response", None) or ""
                if xml_req or xml_res:
                    d.errorprog = "TRACEBACK:\n{}\n\nXML_REQUEST:\n{}\n\nXML_RESPONSE:\n{}".format(
                        traceback.format_exc(), xml_req, xml_res
                    )
                else:
                    d.errorprog = traceback.format_exc()
                d.save()
                logging.error("Error al generar FE: %s\n%s", e, traceback.format_exc())
                if xml_req:
                    logging.error("XML_REQUEST: %s", xml_req[:500])
                if xml_res:
                    logging.error("XML_RESPONSE: %s", xml_res[:500])
                enviar_correo_alerta_operativa(
                    to_address=to_address,
                    from_address=from_email,
                    subject="Error al generar FE",
                    message="Error: {} {}".format(e, traceback.format_exc()),
                    password_email=password_email,
                    xml_request=getattr(self, "xml_request", None),
                    xml_response=getattr(self, "xml_response", None),
                )

        self.view.lblProcesamiento.setText("Sin comprobantes para procesar")
        self.view.avance.actualizar(100)

    # genera facturas con CAEA para el caso de que no haya internet
    def GeneraCAEA(self):
        dia = datetime.now().day
        periodo = FechaMysql()[:6]
        if dia <= 15:
            orden = "1"
        else:
            orden = "2"

        # Antes se usaba .get() fuera del try: sin CAEA para el periodo la
        # excepcion DoesNotExist subia hasta _ejecutar_ciclo_procesamiento y
        # frenaba todo el ciclo (timer detenido, sin envio de correos). Con
        # .first() la ausencia de CAEA deja de ser fatal y ademas se evita el
        # MultipleObjectsReturned de .get() si hubiera mas de un registro.
        datacaea = (
            CAEA.select()
            .where(
                CAEA.periodo == periodo,
                CAEA.orden == orden,
                CAEA.CAEA != "",
            )
            .first()
        )

        data = Encabezado.select().where(
            Encabezado.resultado == "",
            Encabezado.listo == True,
            Encabezado.tipows == "A",
        )
        if not data.exists():
            return

        # Un comprobante pendiente que ya lleva un CAEA de otra quincena le
        # pertenece a esa quincena: lo atiende la rendicion, no este ciclo.
        # Sin este guard el ciclo le sobrescribiria el CAEA con el de la
        # quincena actual y la rendicion de la cerrada se quedaria sin
        # comprobantes para informar.
        if datacaea is not None:
            data = data.where(
                (Encabezado.cae == "")
                | Encabezado.cae.is_null()
                | (Encabezado.cae == datacaea.CAEA)
            )
            if not data.exists():
                return

        reintento_en = getattr(self, "_caea_reintento_en", None)
        if reintento_en is not None and datetime.now() < reintento_en:
            logging.debug(
                "GeneraCAEA en espera por falta de respuesta de AFIP: reintento a las %s",
                reintento_en,
            )
            return

        total = data.count()
        i = 1.0
        if datacaea is None:
            logging.warning(
                "No hay CAEA para periodo %s orden %s: se postergan %s comprobante(s)",
                periodo,
                orden,
                total,
            )
            self._alertar_caea_ausente(periodo, orden, total)
            return

        for d in data:
            self.view.lblProcesamiento.setText(
                "Procesando comprobante {} de {}".format(i, total)
            )
            self.view.avance.actualizar(i / total * 100)
            i += 1

            try:
                # CreaFE recibe el CAEA en d.cae y lo devuelve validado por
                # AFIP: en el regimen CAEA no hay un CAE por comprobante, el
                # codigo de autorizacion es el propio CAEA y lo que AFIP
                # devuelve es el resultado de validarlo. Antes se escribia a
                # mano resultado='A' sin informar nada, asi que el comprobante
                # quedaba "autorizado" localmente y, como resultado != '', el
                # ciclo no lo tomaba mas.
                d.cae = datacaea.CAEA
                ok = self.CreaFE(d, caea=True)
                respuesta_afip = (getattr(self, "xml_response", "") or "").strip()

                if ok:
                    self._caea_reintento_en = None
                    d.cae = self.cae
                    d.resultado = self.resultado
                    # Legacy lee este flag, no resultado: sin marcarlo el
                    # comprobante queda "informado" para el ciclo y pendiente
                    # para los procesos viejos.
                    d.caeainformado = 1
                    d.cbtenro = str(self.comprobante).zfill(8)
                    d.vencecae = (
                        datetime.strptime(self.vencecae, "%Y%m%d")
                        if self.vencecae
                        else datacaea.fchtopeinf
                    )
                elif not respuesta_afip:
                    # AFIP no respondio: no es un rechazo del comprobante, es
                    # el servicio caido. Se deja pendiente y se espera antes de
                    # volver a intentar, para no reintentar cada 500ms.
                    self._caea_reintento_en = (
                        datetime.now() + self.INTERVALO_REINTENTO_CAEA_SIN_RESPUESTA
                    )
                    logging.warning(
                        "AFIP no respondio al informar con CAEA: se reintenta a las %s",
                        self._caea_reintento_en,
                    )
                    continue
                else:
                    # AFIP contesto y rechazo: aca si corresponde marcar error.
                    # El CAEA sigue puesto: era valido, lo que no valido fue el
                    # comprobante.
                    d.resultado = self.resultado or "E"
                    d.errmsg = self.errmsg
                    d.motivoobs = self.motivoobs
                    d.vencecae = datetime.today()
                    d.errorprog = (
                        "CAEA: {caea}\nXML_REQUEST:\n{req}\n\nXML_RESPONSE:\n{res}".format(
                            caea=datacaea.CAEA,
                            req=getattr(self, "xml_request", "") or "",
                            res=respuesta_afip,
                        )
                    )
                    logging.error(
                        "Error al informar FE con CAEA %s: %s %s",
                        d.puntovta,
                        self.errmsg,
                        self.motivoobs,
                    )
                    enviar_correo_alerta_operativa(
                        to_address=_email_alerta_fe_to(),
                        from_address=_email_alerta_fe_from(),
                        subject="Error al informar FE con CAEA",
                        message="CAEA: {caea}\nPto Vta: {pv}\nError: {err}\nObs: {obs}".format(
                            caea=datacaea.CAEA,
                            pv=d.puntovta,
                            err=DeCodifica(self.errmsg or ""),
                            obs=DeCodifica(self.motivoobs or ""),
                        ),
                        password_email=os.getenv("FASA_ERROR_EMAIL_PASSWORD")
                        or os.getenv("SMTP_PASSWORD", ""),
                        xml_request=getattr(self, "xml_request", None),
                        xml_response=getattr(self, "xml_response", None),
                    )

                d.save()
                item = _item_grilla_comprobante(
                    punto_vta=d.puntovta,
                    tipo=d.tipocbte,
                    numero=d.cbtenro,
                    codigo_aut=d.cae,
                    vencimiento=d.vencecae,
                    estado=d.resultado,
                )
                if self.view.gridFacturas.rowCount() > 10:
                    self.view.gridFacturas.removeRow(0)

                self.view.gridFacturas.AgregaItem(
                    items=item, backgroundColor=_color_estado_grilla(d.resultado)
                )
            except Exception:
                # Un comprobante que falla no debe arrastrar al resto ni frenar
                # el ciclo. Se deja pendiente para reintentar en el proximo
                # ciclo en lugar de marcarlo con error.
                logging.exception(
                    "No se pudo procesar el comprobante %s-%s con CAEA",
                    d.puntovta,
                    d.cbtenro,
                )

    def _alertar_caea_ausente(self, periodo, orden, total):
        """Alerta la ausencia de CAEA como maximo una vez por hora.

        El ciclo corre cada 500ms, asi que avisar en cada pasada inundaria la
        cola de correos. El aviso se rate-limitea y el detalle queda siempre en
        el log.
        """
        ahora = datetime.now()
        ultima = getattr(self, "_caea_ausente_alertado_en", None)
        if ultima is not None and ahora - ultima < self.INTERVALO_ALERTA_CAEA_AUSENTE:
            return
        self._caea_ausente_alertado_en = ahora
        enviar_correo_alerta_operativa(
            to_address=_email_alerta_fe_to(),
            from_address=_email_alerta_fe_from(),
            subject="Sin CAEA para el periodo en curso",
            message=(
                "No existe CAEA para el periodo {periodo} orden {orden}.\n"
                "Quedan {total} comprobante(s) pendiente(s) de procesar por CAEA.\n"
                "No se modificaron: se reintentan solos cuando exista el CAEA.\n"
                "Revisar la solicitud automatica de CAEA y la vigencia del codigo."
            ).format(periodo=periodo, orden=orden, total=total),
            password_email=os.getenv("FASA_ERROR_EMAIL_PASSWORD")
            or os.getenv("SMTP_PASSWORD", ""),
        )

    def Constatacion(self):
        data = Constatacion.select().where(
            Constatacion.resultado == "", Constatacion.listo == True
        )
        total = data.count() or 1
        i = 1.0
        wsdc = WSConstComp()

        for d in data:
            if ParamSist.ObtenerParametro("CONSTATACION_COMPROBANTES") == "S":
                if LeerIni(clave="homo") == "N":  # produccion
                    # wsdc.cert_prod = d.empresa.crt.strip().encode('ascii')
                    # wsdc.privatekey_prod = d.empresa.key.strip().encode('ascii')
                    wsdc.cert_prod = d.empresa.crt.strip()
                    wsdc.privatekey_prod = d.empresa.key.strip()
                else:
                    wsdc.cert_homo = LeerIni(clave="cert_homo", key="WSAA")
                    wsdc.privatekey_homo = LeerIni(clave="privatekey_homo", key="WSAA")
                    if not wsdc.cert_homo or not wsdc.privatekey_homo:
                        logging.error(
                            "Constatacion homologacion sin cert_homo/privatekey_homo configurados en WSAA"
                        )
                        continue
                wsdc.empresa = d.empresa.codigo
                wsdc.Cuit = d.empresa.cuit
                self.view.lblProcesamiento.setText(
                    "Constatando comprobante {} de {}".format(i, total)
                )
                self.view.avance.actualizar(i / total * 100)
                try:
                    ok = wsdc.Comprobar(
                        cbte_modo=d.cbtemodo,
                        cuit_emisor=d.cuitemisor,
                        pto_vta=d.ptovta,
                        cbte_tipo=d.cbtetipo,
                        cbte_nro=d.cbtenro,
                        cbte_fch=FechaMysql(d.fechacbte),
                        imp_total=d.imptotal,
                        cod_autorizacion=d.codaut,
                        doc_tipo_receptor=d.doctiporec,
                        doc_nro_receptor=d.docnrorec,
                    )
                    if ok:
                        d.resultado = "A"
                        d.obs = ""
                        # padron = PadronAfip()
                        # ok = padron.ConsultarPersona(cuit=d.cuitemisor)
                        # if not ok:
                        #     d.resultado = 'R'
                        #     d.obs = "Error de constancia, verifique el cuit"
                    else:
                        d.resultado = wsdc.Resultado
                        d.errmsg = wsdc.ErrMsg
                        d.obs = wsdc.Obs
                except:
                    d.resultado = "E"
                    d.listo = False
                    d.excepcion = traceback.format_exc()
            else:
                d.resultado = "A"
                d.obs = "No se estan validando los datos debido a los parametros establecidos"
                d.listo = False
            item = _item_grilla_comprobante(
                punto_vta=d.ptovta,
                tipo=d.cbtetipo,
                numero=d.cbtenro,
                codigo_aut=d.codaut,
                vencimiento=d.fechacbte,
                mensaje="Constatacion",
                estado=d.resultado,
            )
            if self.view.gridFacturas.rowCount() > 10:
                self.view.gridFacturas.removeRow(0)

            self.view.gridFacturas.AgregaItem(
                items=item,
                backgroundColor=_color_estado_grilla(d.resultado, "Constatacion"),
            )
            d.save()

    def ObtieneDatosCUIT(self):

        cuit_consultar = CUIT.select().where(CUIT.listo == True, CUIT.resultado == "")
        for cuit in cuit_consultar:
            item = _item_grilla_comprobante(
                numero=cuit.cuit_consultado, mensaje="Consulta CUIT", estado="P"
            )
            if self.view.gridFacturas.rowCount() > 10:
                self.view.gridFacturas.removeRow(0)
            self.view.gridFacturas.AgregaItem(
                items=item, backgroundColor=_color_estado_grilla("P", "Consulta CUIT")
            )
            if ParamSist.ObtenerParametro("CONSULTA_CUIT") == "S":
                padron = PadronAfip()
                padron.Cuit = cuit.empresa.cuit
                padron.cert_prod = cuit.empresa.crt
                padron.privatekey_prod = cuit.empresa.key
                padron.empresa = cuit.empresa.codigo
                padron.cuit_emisor = _normalizar_texto_config(cuit.empresa.cuit)
                try:
                    ok = padron.ConsultarPersona(
                        cuit=str(cuit.cuit_consultado).replace("-", "")
                    )
                    if not ok:
                        cuit.resultado = "R"
                        cuit.errmsg = padron.errores[:100]
                    else:
                        cuit.localidad = padron.localidad
                        cuit.denominacion = padron.denominacion.replace(",", "")
                        cuit.provincia = padron.provincia
                        cuit.tipo_doc = padron.tipo_doc
                        cuit.estado = padron.estado
                        cuit.direccion = padron.direccion
                        cuit.cp = padron.cod_postal
                        cuit.ret_iva = padron.imp_iva
                        cuit.monotributo = padron.monotributo
                        cuit.empleador = padron.empleador
                        cuit.resultado = "A"
                except:
                    cuit.resultado = "E"
                    cuit.errmsg = padron.errores

                wsfecred = WsFECred()
                try:
                    if cuit.empresa.emitefce:
                        wsfecred.Cuit = cuit.empresa.cuit
                        wsfecred.cert_prod = cuit.empresa.crt
                        wsfecred.privatekey_prod = cuit.empresa.key
                        wsfecred.empresa = cuit.empresa.codigo
                        wsfecred.cuit_emisor = _normalizar_texto_config(cuit.empresa.cuit)
                        obligado, minimo = wsfecred.ConsultarMontoObligado(
                            str(cuit.cuit_consultado).replace("-", ""),
                            cuit.empresa.cuit,
                        )
                        cuit.monto_obligado = minimo
                        cuit.fce = obligado
                        if wsfecred.ErrMsg:
                            cuit.errmsg = wsfecred.ErrMsg
                    else:
                        cuit.monto_obligado = 0
                        cuit.fce = 0
                except:
                    cuit.resultado = "E"
                    cuit.errmsg = wsfecred.ErrMsg
            else:
                cuit.resultado = "A"
            cuit.listo = False
            cuit.save()

    def ImpresionFactura(self):
        facturas = Cabfact.select().where(Cabfact.listo == True)
        for f in facturas:
            try:
                controlador = ImpresionComprobantesController()
                controlador.nrelacion = f.nrelacion
                controlador.idcabfact = f.idcabfact
                # controlador.imprime(nrelacion=f.nrelacion, idcabfact=f.idcabfact)
                controlador.start()
                # controlador.join()
                f.listo = False
                f.save()
            except Exception as e:
                f.error = "Error: {}".format(e)
                f.save()
            item = _item_grilla_comprobante(
                numero=getattr(f, "nrelacion", ""),
                codigo_aut=f.razon_social,
                mensaje="Genera Comprobante",
                estado="P",
            )
            if self.view.gridFacturas.rowCount() > 10:
                self.view.gridFacturas.removeRow(0)
            self.view.gridFacturas.AgregaItem(
                items=item,
                backgroundColor=_color_estado_grilla("P", "Genera Comprobante"),
            )

    def EnviaCorreos(self):
        if not self._envio_emails_activo():
            self._actualizar_estado_operativo_emails()
            return

        reactivar_emails_retrasados()

        # Limpiar tareas finalizadas para no acumular referencias ni reenviar IDs en curso
        for email_id, future in list(self._email_futures.items()):
            if future.done():
                try:
                    future.result()
                except Exception:
                    logging.exception(f"Error en tarea de envío de email ID {email_id}")
                self._email_futures.pop(email_id, None)

        self._actualizar_estado_operativo_emails()

        # Obtener correos pendientes que no estén siendo procesados actualmente
        # y que no tengan un timestamp de procesamiento reciente (últimos 5 minutos)
        cinco_minutos_atras = datetime.now() - timedelta(minutes=5)
        pendientes = EmailPendiente.select().where(
            (EmailPendiente.estado == "pendiente")
            & (EmailPendiente.intentos < 3)
            & (
                (EmailPendiente.procesando_desde.is_null())
                | (EmailPendiente.procesando_desde < cinco_minutos_atras)
            )
        )
        ids_pendientes = [e.id for e in pendientes]

        if self.view.gridFacturas.rowCount() > 10:
            self.view.gridFacturas.removeRow(0)

        if not ids_pendientes:
            self._actualizar_estado_operativo_emails()
            return

        ids_a_enviar = [
            email_id
            for email_id in ids_pendientes
            if email_id not in self._email_futures
        ]
        if not ids_a_enviar:
            self._actualizar_estado_operativo_emails()
            return

        logging.info(
            f"Encontrados {len(ids_pendientes)} correos pendientes. Encolando {len(ids_a_enviar)} nuevos."
        )
        item = _item_grilla_comprobante(
            mensaje=f"Enviando {len(ids_a_enviar)} correos pendientes...", estado="P"
        )
        self.view.gridFacturas.AgregaItem(
            items=item, backgroundColor=_color_estado_grilla("P", item[7])
        )

        # Ejecutar en paralelo reutilizando un único pool para evitar crear hilos/conexiones sin control
        for email_id in ids_a_enviar:
            self._email_futures[email_id] = self._email_executor.submit(
                enviar_email_en_hilo, email_id
            )
        self._actualizar_estado_operativo_emails()
