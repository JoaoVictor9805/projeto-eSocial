import unittest

import customtkinter as ctk

from src.ui_app import (
    _aplicar_edicao_mascara_data,
    _aplicar_edicao_mascara_hora,
    _atualizar_estado_campos_horario,
    _definir_texto_entry,
)


class TestMascaraHorarioUI(unittest.TestCase):
    def test_mascara_hora_mantem_dois_pontos_e_avanca_cursor(self) -> None:
        txt, pos = _aplicar_edicao_mascara_hora("", "insert", 0, char="1")
        self.assertEqual(txt, "1_:__")
        self.assertEqual(pos, 1)

        txt, pos = _aplicar_edicao_mascara_hora(txt, "insert", pos, char="4")
        self.assertEqual(txt, "14:__")
        self.assertEqual(pos, 3)

        txt, pos = _aplicar_edicao_mascara_hora(txt, "insert", pos, char="3")
        self.assertEqual(txt, "14:3_")
        self.assertEqual(pos, 4)

        txt, pos = _aplicar_edicao_mascara_hora(txt, "insert", pos, char="0")
        self.assertEqual(txt, "14:30")
        self.assertEqual(pos, 5)

        txt, pos = _aplicar_edicao_mascara_hora(txt, "backspace", 3)
        self.assertEqual(txt, "1_:30")
        self.assertEqual(pos, 1)

    def test_mascara_hora_normaliza_h_mm_ao_colar(self) -> None:
        txt, pos = _aplicar_edicao_mascara_hora("", "insert", 0, char="8:30")
        self.assertEqual(txt, "08:30")
        self.assertEqual(pos, 5)

    def test_mascara_data_continua_preservando_barras(self) -> None:
        txt, pos = _aplicar_edicao_mascara_data("", "insert", 0, char="09122026")
        self.assertEqual(txt, "09/12/2026")
        self.assertEqual(pos, 10)

    def test_estado_horario_desabilitado_quando_datas_diferentes(self) -> None:
        root = ctk.CTk()
        root.withdraw()
        try:
            ent_di = ctk.CTkEntry(root)
            ent_df = ctk.CTkEntry(root)
            ent_hi = ctk.CTkEntry(root)
            ent_hf = ctk.CTkEntry(root)

            ent_di.insert(0, "09/12/2026")
            ent_df.insert(0, "09/12/2026")
            ent_hi.insert(0, "00:00")
            ent_hf.insert(0, "23:50")

            _atualizar_estado_campos_horario(ent_di, ent_df, ent_hi, ent_hf)
            self.assertEqual(ent_hi.cget("state"), "normal")
            self.assertEqual(ent_hf.cget("state"), "normal")

            ent_df.delete(0, "end")
            ent_df.insert(0, "10/12/2026")
            _atualizar_estado_campos_horario(ent_di, ent_df, ent_hi, ent_hf)
            self.assertEqual(ent_hi.cget("state"), "disabled")
            self.assertEqual(ent_hf.cget("state"), "disabled")
            self.assertTrue(ent_hi.winfo_manager() == "" and ent_hi.cget("text_color") == ("gray60", "gray45"))

            # Mesmo desabilitado, _definir_texto_entry consegue atualizar o valor programaticamente
            _definir_texto_entry(ent_hi, "08:00")
            self.assertEqual(ent_hi.get(), "08:00")
            self.assertEqual(ent_hi.cget("state"), "disabled")
        finally:
            root.destroy()


if __name__ == "__main__":
    unittest.main()
