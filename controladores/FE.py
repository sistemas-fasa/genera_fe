#!/usr/bin/python
# -*- coding=utf-8 -*-
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by the
# Free Software Foundation; either version 3, or (at your option) any later
# version.
#
# This program is distributed in the hope that it will be useful, but
# WITHOUT ANY WARRANTY; without even the implied warranty of MERCHANTIBILITY
# or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU General Public License
# for more details.

"Modulo para generar y autorizar las facturas electronicas"

import base64
import json
import logging
import os
import sys
from datetime import datetime
from os.path import abspath
from time import sleep
from xml.etree import ElementTree

import qrcode

from controladores.pyqr import PyQR
from libs import Ventanas
from libs.Utiles import (
    LeerIni,
    LeerTimeoutAFIP,
    ubicacion_sistema,
    inicializar_y_capturar_excepciones,
    FechaMysql,
)
from pyafipws.wsaa import WSAA
from pyafipws.wscdc import WSCDC
from pyafipws.wsfev1 import WSFEv1


def _afip_timeout():
    return LeerTimeoutAFIP()


def _normalizar_cuit(valor):
    """CUIT para FEAuthRequest: siempre str de digitos, nunca bytes.

    Main.CreaFE y otros callers asignan cuit_emisor como bytes
    (d.empresa.cuit.encode('ascii')) y pysimplesoap lo serializa como
    <Cuit>b'...'</Cuit>, que ARCA rechaza con System.FormatException
    (ParseInt64) en CompUltimoAutorizado. Centralizar aca evita
    repetir el decode en cada metodo.
    """
    if isinstance(valor, (bytes, bytearray)):
        valor = bytes(valor).decode("ascii", errors="ignore")
    return str(valor or "").strip()


# CUITs que solo existen en homologacion. Si alguno llega a produccion
# (homo=N) ARCA lo rechaza; mejor frenar con mensaje claro que comer un
# SoapFault críptico.
CUITS_SOLO_HOMOLOGACION = frozenset({"20233472035"})


def _cuit_para_afip(valor):
    """Normaliza el CUIT y valida que no sea de homologacion en produccion."""
    cuit = _normalizar_cuit(valor)
    if cuit and LeerIni(clave="homo") != "S" and cuit in CUITS_SOLO_HOMOLOGACION:
        raise RuntimeError(
            "CUIT {} es de homologación y el sistema está en producción "
            "(homo=N). Revisar fe.empresas.cuit de la empresa emisora: "
            "tiene que ser el CUIT real, no el de staging. No se llama a ARCA.".format(
                cuit
            )
        )
    return cuit


def _ta_es_homologacion(ta):
    """True si el ticket fue emitido por el WSAA de homologacion."""
    return "wsaahomo" in str(ta or "").lower()


def _fecha_respuesta_wsfe(xml_respuesta):
    if not xml_respuesta:
        return "no informada"
    try:
        fecha = ElementTree.fromstring(xml_respuesta).findtext(
            "./{*}Header/{*}FEHeaderInfo/{*}fecha"
        )
        if fecha and fecha.strip():
            return datetime.fromisoformat(fecha.strip()).isoformat()
    except (ElementTree.ParseError, ValueError):
        return "no legible"
    return "no informada"


class FEv1(WSFEv1):
    wsfev1 = None
    PRODUCTOYSERVICIOS = 3
    SERVICIOS = 2
    PRODUCTOS = 1
    ID_IMP_PCIAL = 2
    TASA_IVA = {"0.0": 3, "10.5": 4, "21.0": 5, "27.0": 6}
    Cuit = ""
    privatekey_homo = LeerIni(clave="privatekey_homo", key="WSAA")
    cert_homo = LeerIni(clave="cert_homo", key="WSAA")
    url_homo = LeerIni(clave="url_homo", key="WSAA")
    # cacert = "conf/afip_ca_info.crt"
    cacert = True
    cert_prod = LeerIni(clave="cert_prod", key="WSAA")
    privatekey_prod = LeerIni(clave="privatekey_prod", key="WSAA")
    url_prod = LeerIni(clave="url_prod", key="WSAA")
    cuit_emisor = LeerIni(clave="cuit", key="WSFEv1")
    empresa = 1  ##empresa por defecto

    def __init__(self):
        WSFEv1.__init__(self)
        # cualquier otro valor que no sea "S" toma como que fuese de produccion
        if (
            LeerIni(clave="homo") != "S"
        ):  # si no es homologacion traigo la url de produccion
            self.WSDL = LeerIni(clave="url_prod", key="WSFEv1")

    # crea ticket de acceso verificando que ya no tenga abierto uno
    def CreaTA(self):
        ta = self.Autenticar()
        return ta

    # obtiene el ultimo comprobante autorizado segun el tipo y punto de venta
    @inicializar_y_capturar_excepciones
    def UltimoComprobante(self, tipo=1, ptovta=1):
        # Cuit DEBE ser str. Main.CreaFE asigna cuit_emisor como bytes
        # (d.empresa.cuit.encode('ascii')) y pysimplesoap no tiene entrada para
        # bytes en TYPE_MARSHAL_FN: cae al default str() y arma el nodo XML como
        # <Cuit>b'30522884363'</Cuit>. AFIP deserializa FEAuthRequest.Cuit con
        # Int64.Parse y responde:
        #   System.FormatException: Input string was not in a correct format
        # via CompUltimoAutorizado, lo que corta la emision del comprobante.
        cuit = _cuit_para_afip(self.cuit_emisor)
        self.Cuit = cuit
        logging.debug(
            "Calling CompUltimoAutorizado con tipo_cbte={}, punto_vta={}, cuit={}".format(
                tipo, ptovta, self.Cuit
            )
        )
        lanzar_excepciones = self.LanzarExcepciones
        try:
            # PyAfipWs puede ocultar el error de socket detrás de un TypeError.
            self.LanzarExcepciones = True
            for espera in (1, 2, None):
                try:
                    ultimo = self.CompUltimoAutorizado(tipo_cbte=tipo, punto_vta=ptovta)
                    break
                except (ConnectionResetError, ConnectionAbortedError, TypeError) as error:
                    desconexion = error.__context__ if isinstance(error, TypeError) else error
                    if not isinstance(desconexion, (ConnectionResetError, ConnectionAbortedError)):
                        raise
                    if espera is None:
                        raise desconexion from None
                    logging.warning(
                        "Se interrumpió la consulta a WSFE (%s). Reintento en %s s.",
                        desconexion,
                        espera,
                    )
                    sleep(espera)
        finally:
            self.LanzarExcepciones = lanzar_excepciones
        logging.debug("CompUltimoAutorizado response: {}".format(ultimo))
        return ultimo

    @inicializar_y_capturar_excepciones
    def Autenticar(self, *args, **kwargs):
        if "service" in kwargs:
            service = kwargs["service"]
        else:
            service = "wsfe"
        wsaa = WSAA()
        archivo = ubicacion_sistema() + service + "-" + str(self.empresa) + "-ta.xml"
        logging.debug("archivo a generar {}".format(archivo))
        try:
            file = open(archivo, "r")
            ta = file.read()
            file.close()
        except:
            ta = ""

        if ta == "":  # si no existe el archivo se solicita un ticket
            solicitar = True
        else:
            ok = wsaa.AnalizarXml(ta)
            expiracion = wsaa.ObtenerTagXml("expirationTime")
            solicitar = wsaa.Expirado(
                expiracion
            )  # si el ticket esta vencido se solicita uno nuevo
            logging.debug("Fecha expiracion de ticket acceso {}".format(expiracion))
            # El TA en disco puede ser de otro entorno (ej. se copió el
            # wsfe-*-ta.xml de homologación a producción): reutilizarlo
            # manda un ticket de wsaahomo contra ARCA productiva y viceversa.
            if not solicitar and _ta_es_homologacion(ta) != (
                LeerIni(clave="homo") == "S"
            ):
                logging.warning(
                    "Ticket de acceso en disco de otro entorno "
                    "(homologación/producción); se solicita uno nuevo"
                )
                solicitar = True

        if solicitar:
            # Generar un Ticket de Requerimiento de Acceso(TRA)
            tra = wsaa.CreateTRA(service=service)
            logging.debug("TRA generated: {}".format(tra))
            # Generar el mensaje firmado(CMS)
            if LeerIni(clave="homo") == "S":  # homologacion
                cms = wsaa.SignTRA(tra, self.cert_homo, self.privatekey_homo)
                logging.debug("CMS generated: {}".format(cms))
                ok = wsaa.Conectar(
                    "", self.url_homo, timeout=_afip_timeout()
                )  # Homologación
                logging.debug("Connected to WSAA homologation: {}".format(ok))
            else:
                if not os.path.isfile(abspath(self.cert_prod)) or not os.path.isfile(
                    abspath(self.privatekey_prod)
                ):
                    logging.error(
                        "no existen los certificado {} key {} ".format(
                            self.cert_prod, self.privatekey_prod
                        )
                    )
                cms = wsaa.SignTRA(
                    tra, abspath(self.cert_prod), abspath(self.privatekey_prod)
                )
                logging.debug("CMS generated: {}".format(cms))
                ok = wsaa.Conectar(
                    "", self.url_prod, cacert=self.cacert, timeout=_afip_timeout()
                )  # Produccion
                logging.debug("Connected to WSAA production: {}".format(ok))

            # Llamar al web service para autenticar
            ta = wsaa.LoginCMS(cms)
            # Convertir a string si es necesario (algunos devuelven objetos XML)
            if not isinstance(ta, str):
                ta = str(ta)
            logging.debug("LoginCMS response: {}".format(ta))

            # Grabo el ticket de acceso para poder reutilizarlo
            file = open(archivo, "w")
            file.write(ta)
            file.close()
        # devuelvo el ticket de acceso
        return ta

    @inicializar_y_capturar_excepciones
    def ConstatarComprobantes(self, *args, **kwargs):
        cbte_modo = kwargs["cbte_modo"]  # modalidad de emision: CAI, CAE, CAEA
        if "cuit_emisor" in kwargs:
            cuit_emisor = kwargs["cuit_emisor"]
        else:
            cuit_emisor = self.cuit_emisor  # proveedor
        pto_vta = kwargs["pto_vta"]  # punto de venta habilitado en AFIP
        cbte_tipo = kwargs["cbte_tipo"]  # 1: factura A (ver tabla de parametros)
        cbte_nro = kwargs["cbte_nro"]  # numero de factura
        cbte_fch = kwargs["cbte_fch"]  # fecha en formato aaaammdd
        imp_total = kwargs["imp_total"]  # importe total
        cod_autorizacion = kwargs["cod_autorizacion"]  # numero de CAI, CAE o CAEA
        doc_tipo_receptor = kwargs[
            "doc_tipo_receptor"
        ]  # CUIT (obligatorio Facturas A o M)
        doc_nro_receptor = kwargs["doc_nro_receptor"]  # numero de CUIT del cliente
        wscdc = WSCDC()
        if LeerIni(clave="homo") == "S":
            wscdc.Conectar("")
        else:
            wscdc.Conectar("", wsdl=LeerIni(clave="url_prod", key="WSCDC"))
        ta = self.Autenticar(service="wscdc")
        wscdc.SetTicketAcceso(ta_string=ta)
        wscdc.SetParametros(cuit=_cuit_para_afip(self.cuit_emisor), token=self.Token, sign=self.Sign)
        ok = wscdc.ConstatarComprobante(
            cbte_modo,
            cuit_emisor,
            pto_vta,
            cbte_tipo,
            cbte_nro,
            cbte_fch,
            imp_total,
            cod_autorizacion,
            doc_tipo_receptor,
            doc_nro_receptor,
        )
        # if not ok:
        #     Ventanas.showAlert(LeerIni('nombre_sistema'), "ERROR: {}".format(wscdc.ErrMsg))
        self.ErrMsg = wscdc.ErrMsg
        self.Resultado = wscdc.Resultado
        self.Obs = wscdc.Obs
        return ok

    def EstadoServidores(self):

        ta = self.Autenticar()
        self.Dummy()
        Ventanas.showAlert(
            LeerIni("nombre_sistema"),
            "appserver status {} dbserver status {} authserver status {}".format(
                self.AppServerStatus, self.DbServerStatus, self.AuthServerStatus
            ),
        )

    def SolicitarCAEA(self, periodo, orden, *args, **kwargs):
        wsdl = self.WSDL
        print("WSDL {}".format(wsdl))
        cache = None
        proxy = ""
        wrapper = ""  # "pycurl"
        cacert = True  # geotrust.crt"
        ok = self.Conectar(cache, wsdl, proxy, wrapper, cacert, timeout=_afip_timeout())
        if not ok:
            raise RuntimeError(self.Excepcion)

        ta = self.Autenticar()
        self.SetTicketAcceso(ta_string=ta)
        self.Cuit = _cuit_para_afip(self.cuit_emisor)
        # consulto CAEA ya solicitado
        CAEA = self.CAEAConsultar(periodo, orden)

        if not CAEA:  # si no tengo ya solicitado uno lo solicito
            # La solicitud reinicia los campos de diagnóstico de la consulta.
            consulta_codigo = self.ErrCode
            consulta_mensaje = self.ErrMsg
            hora_local_solicitud = datetime.now().astimezone().isoformat()
            self.CAEASolicitar(periodo, orden)
            if not self.CAEA:
                logging.error(
                    "Obtención de CAEA sin resultado (periodo=%s orden=%s cuit_emisor_final=%s). "
                    "FECAEAConsultar: codigo=%s mensaje=%r. "
                    "FECAEASolicitar: codigo=%s mensaje=%r "
                    "hora_local=%s fecha_wsfe=%s",
                    periodo,
                    orden,
                    str(self.Cuit).strip()[-4:] if self.Cuit else "no configurado",
                    consulta_codigo or "sin código",
                    consulta_mensaje or "sin mensaje",
                    self.ErrCode or "sin código",
                    self.ErrMsg or "sin mensaje",
                    hora_local_solicitud,
                    _fecha_respuesta_wsfe(self.XmlResponse),
                )

        return self.CAEA

    def InformarCAEASinMovimiento(self, ptovta, caea):
        wsdl = self.WSDL
        print("WSDL {}".format(wsdl))
        cache = None
        proxy = ""
        wrapper = ""  # "pycurl"
        cacert = True  # geotrust.crt"
        ok = self.Conectar(cache, wsdl, proxy, wrapper, cacert, timeout=_afip_timeout())
        if not ok:
            raise RuntimeError(self.Excepcion)
        ta = self.Autenticar()
        self.SetTicketAcceso(ta_string=ta)
        self.Cuit = _cuit_para_afip(self.cuit_emisor)
        self.CAEASinMovimientoInformar(ptovta, caea)
        # pyafipws no lanza cuando ARCA rechaza el aviso: deja el resultado en
        # self.Resultado y el motivo en self.ErrMsg. Sin esta guarda el
        # rendido marcaba el punto de venta como "sin movimiento informado"
        # aunque ARCA hubiera contestado un error (por ejemplo 1204).
        resultado = str(getattr(self, "Resultado", "") or "").strip().upper()
        if resultado != "A":
            motivo = str(getattr(self, "ErrMsg", "") or "").strip()
            obs = str(getattr(self, "Obs", "") or "").strip()
            raise RuntimeError(
                "ARCA no acepto el aviso de CAEA sin movimiento de {}: "
                "Resultado={} ErrMsg={} Obs={}".format(
                    ptovta, resultado or "-", motivo or "-", obs or "-"
                )
            )


class PyQRv1(PyQR):
    def __init__(self):
        super().__init__()

    def GenerarImagen(
        self,
        ver=1,
        fecha="2020-10-13",
        cuit=30000000007,
        pto_vta=10,
        tipo_cmp=1,
        nro_cmp=94,
        importe=12100,
        moneda="PES",
        ctz=1.000,
        tipo_doc_rec=80,
        nro_doc_rec=20000000001,
        tipo_cod_aut="E",
        cod_aut=70417054367476,
    ):
        "Generar una im�gen con el c�digo QR"
        # basado en: https://www.afip.gob.ar/fe/qr/especificaciones.asp
        datos_cmp = {
            "ver": int(ver),
            "fecha": fecha,
            "cuit": int(cuit),
            "ptoVta": int(pto_vta),
            "tipoCmp": int(tipo_cmp),
            "nroCmp": int(nro_cmp),
            "importe": float(importe),
            "moneda": moneda,
            "ctz": float(ctz),
            "tipoDocRec": int(tipo_doc_rec),
            "nroDocRec": int(nro_doc_rec),
            "tipoCodAut": tipo_cod_aut,
            "codAut": int(cod_aut),
        }

        # convertir a representación json y codificar en base64:
        datos_cmp_json = json.dumps(datos_cmp)
        data_bytes = datos_cmp_json.encode("utf-8")
        url = self.URL % (base64.b64encode(data_bytes))

        qr = qrcode.QRCode(
            version=self.qr_ver,
            error_correction=self.error_correction,
            box_size=self.box_size,
            border=self.border,
        )
        qr.add_data(url)
        qr.make(fit=True)

        img = qr.make_image(fill_color="black", back_color="white")

        img.save(self.Archivo, "PNG")
        return url


if __name__ == "__main__":
    if "--caea" in sys.argv:
        periodo = FechaMysql()[:6]

        if FechaMysql()[-2:] > "15":
            orden = "2"
        else:
            orden = "1"

        wsfe = FEv1()
        caea = wsfe.SolicitarCAEA(periodo, orden)
        print("CAEA {}".format(caea))
