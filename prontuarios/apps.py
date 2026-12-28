from django.apps import AppConfig


class ProntuariosConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "prontuarios"

    def ready(self):
        # iPhone manda foto em HEIC por padrão quando a paciente escolhe uma
        # foto já existente na galeria (em vez de tirar na hora pela câmera)
        # — sem isso, o Pillow não abre o arquivo e a validação da foto do
        # rosto (obrigatória no link público, ver forms.AnamnesePublicaForm)
        # rejeita o envio sem nenhum aviso claro pra quem preenche.
        import pillow_heif

        pillow_heif.register_heif_opener()
