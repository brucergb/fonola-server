"""La configuración por variables de entorno."""
import pytest

from fonola_server import config


def test_sin_nada_quedan_los_valores_de_siempre():
    assert config.load({}) == config.Config()


def test_lee_textos_numeros_y_si_o_no():
    c = config.load({"FONOLA_MUSIC": "/music", "FONOLA_PORT": "9000", "FONOLA_SIMILAR": "0", "FONOLA_WRITE_RATINGS": "Sí"})
    assert (c.music_root, c.web_port, c.fonola_similar, c.fonola_write_ratings) == ("/music", 9000, False, True)


def test_una_variable_en_blanco_es_como_no_ponerla():
    assert config.load({"FONOLA_PORT": "", "FONOLA_OLLAMA_MODEL": " "}) == config.Config()


@pytest.mark.parametrize("env", [{"FONOLA_PORT": "abc"}, {"FONOLA_SIMILAR": "quizá"}])
def test_lo_que_no_se_entiende_dice_cual_es(env):
    with pytest.raises(SystemExit, match=next(iter(env))):
        config.load(env)
