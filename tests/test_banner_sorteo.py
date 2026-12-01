"""Tira promocional "Sorteo Mes Aniversario" al pie de la factura.

Solo fe.empresas.id = 1 y solo comprobantes emitidos entre el 01/12/2026 y
el 24/12/2026. El banner va en la franja y158.7-222 de todas las páginas
(opción A 190x63, prioridad 4) y se baja a 19 ítems por hoja.
"""

import datetime
import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))


class TestPromoSorteoAplica(unittest.TestCase):
    def test_empresa_1_en_rango(self):
        from controladores.ImpresionComprobantes import _promo_sorteo_aplica

        self.assertTrue(_promo_sorteo_aplica(1, datetime.date(2026, 12, 10)))

    def test_bordes_inclusive(self):
        from controladores.ImpresionComprobantes import _promo_sorteo_aplica

        self.assertTrue(_promo_sorteo_aplica(1, datetime.date(2026, 12, 1)))
        self.assertTrue(_promo_sorteo_aplica(1, datetime.date(2026, 12, 24)))

    def test_fuera_de_rango(self):
        from controladores.ImpresionComprobantes import _promo_sorteo_aplica

        self.assertFalse(_promo_sorteo_aplica(1, datetime.date(2026, 11, 30)))
        self.assertFalse(_promo_sorteo_aplica(1, datetime.date(2026, 12, 25)))
        self.assertFalse(_promo_sorteo_aplica(1, datetime.date(2027, 1, 6)))

    def test_solo_empresa_1(self):
        from controladores.ImpresionComprobantes import _promo_sorteo_aplica

        self.assertFalse(_promo_sorteo_aplica(2, datetime.date(2026, 12, 10)))
        self.assertFalse(_promo_sorteo_aplica(3, datetime.date(2026, 12, 10)))
        self.assertFalse(_promo_sorteo_aplica(None, datetime.date(2026, 12, 10)))

    def test_acepta_datetime_y_texto(self):
        from controladores.ImpresionComprobantes import _promo_sorteo_aplica

        self.assertTrue(
            _promo_sorteo_aplica(1, datetime.datetime(2026, 12, 10, 15, 30))
        )
        self.assertFalse(_promo_sorteo_aplica(1, "no-es-fecha"))

    def test_rango_configurable(self):
        from controladores.ImpresionComprobantes import _promo_sorteo_aplica

        self.assertTrue(
            _promo_sorteo_aplica(
                1, datetime.date(2027, 1, 5), "20270101", "20270106"
            )
        )
        self.assertFalse(
            _promo_sorteo_aplica(
                1, datetime.date(2026, 12, 10), "20270101", "20270106"
            )
        )


class TestBannerPiePagina(unittest.TestCase):
    def test_elemento_con_coordenadas_y_prioridad(self):
        from controladores.ImpresionComprobantes import (
            BANNER_SORTEO_COORDS,
            BANNER_SORTEO_PRIORIDAD,
        )
        from controladores.PyFPDF import PyFPDFPlantilla

        # El controlador usa los mismos valores para AgregarCampo.
        self.assertEqual(BANNER_SORTEO_COORDS, (10, 158.7, 200, 222))
        self.assertGreater(BANNER_SORTEO_PRIORIDAD, 3)

        impre = PyFPDFPlantilla()
        impre.CargarFormato("plantillas/factura_qr.csv")
        x1, y1, x2, y2 = BANNER_SORTEO_COORDS
        impre.AgregarCampo(
            "BannerSorteo", "I", x1, y1, x2, y2,
            None, 0, False, False, False,
            0, 0xFFFFFF, "L", "plantillas/sorteo_2026.png",
            BANNER_SORTEO_PRIORIDAD,
        )
        elementos = {e["name"]: e for e in impre.elements}
        self.assertIn("BannerSorteo", elementos)
        banner = elementos["BannerSorteo"]
        self.assertEqual(banner["type"], "I")
        self.assertEqual(
            (banner["x1"], banner["y1"], banner["x2"], banner["y2"]),
            (10, 158.7, 200, 222),
        )
        self.assertEqual(banner["priority"], BANNER_SORTEO_PRIORIDAD)

    def test_render_con_banner_no_cuelga(self):
        """Regresión: PlantillaComprobante.set colgaba con fpdf 1.7.2."""
        import tempfile

        from controladores.PyFPDF import PyFPDFPlantilla

        with tempfile.TemporaryDirectory() as tmp:
            salida = os.path.join(tmp, "factura_banner.pdf")
            impre = PyFPDFPlantilla()
            impre.CargarFormato("plantillas/factura_qr.csv")
            impre.AgregarCampo(
                "BannerSorteo", "I", 10, 158.7, 200, 222,
                None, 0, False, False, False,
                0, 0xFFFFFF, "L", "plantillas/sorteo_2026.png", 4,
            )
            impre.CrearPlantilla()
            impre.EstableceCampo("TOTAL", 121.0)
            impre.AgregarDato("Item.Descripcion01", "Articulo de prueba")
            impre.ProcesarPlantilla(hojas=1, num_copias=1)
            impre.GenerarPDF(salida)
            self.assertTrue(os.path.isfile(salida))
            self.assertGreater(os.path.getsize(salida), 10000)


if __name__ == "__main__":
    unittest.main(verbosity=2)
