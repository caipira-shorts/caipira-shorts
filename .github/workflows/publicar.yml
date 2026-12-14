name: publicar-caipira

on:
  schedule:
    - cron: "17 12,22 * * *"   # 2 vídeos por dia (UTC) = 09:17 e 19:17 em Brasília
  workflow_dispatch:
    inputs:
      tema:
        description: "Tema (vazio = próximo da lista temas.txt)"
        required: false
      testar:
        description: "Só renderizar, sem publicar"
        type: boolean
        default: true

permissions:
  contents: write

concurrency:
  group: publicar-caipira
  cancel-in-progress: false

jobs:
  publicar:
    runs-on: ubuntu-latest
    timeout-minutes: 40
    steps:
      - uses: actions/checkout@v4

      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
          cache: pip

      - name: Instalar ffmpeg e fonte
        run: |
          sudo apt-get update
          sudo apt-get install -y ffmpeg fonts-montserrat

      - run: pip install -r requirements.txt

      - name: Gerar e publicar
        env:
          GEMINI_API_KEY: ${{ secrets.GEMINI_API_KEY }}
          YT_CLIENT_ID: ${{ secrets.YT_CLIENT_ID }}
          YT_CLIENT_SECRET: ${{ secrets.YT_CLIENT_SECRET }}
          YT_REFRESH_TOKEN: ${{ secrets.YT_REFRESH_TOKEN }}
          IG_USER_ID: ${{ secrets.IG_USER_ID }}
          IG_TOKEN: ${{ secrets.IG_TOKEN }}
          DESTINOS: youtube   # troque por youtube,instagram quando o Instagram estiver pronto
          PRIVACY_STATUS: private
          # 0 = fica privado até você aprovar no YouTube Studio.
          # Ex.: 12 = sobe privado e vira público sozinho em 12h (apague antes se não gostar).
          HORAS_ATE_PUBLICAR: "0"
          # 0 = se a voz do Gemini falhar, o job para sem publicar (o horário seguinte tenta de novo).
          # 1 = aceita a voz reserva, sem sotaque. Em modo teste a reserva sempre vale.
          PERMITIR_VOZ_RESERVA: "0"
          TESTAR: ${{ (github.event_name == 'workflow_dispatch' && inputs.testar) && '1' || '0' }}
          TEMA: ${{ inputs.tema }}
        run: python pipeline.py

      - name: Guardar vídeo e roteiro
        if: always()
        uses: actions/upload-artifact@v4
        with:
          name: short
          path: saida/
          if-no-files-found: ignore
          retention-days: 7

      # always(): se o vídeo já subiu e a execução falhou depois (ex.: timeout), o tema ainda é gravado.
      # Em modo teste não grava; sem mudança em estado/ também não commita nada.
      - name: Salvar estado dos temas
        if: always() && !(github.event_name == 'workflow_dispatch' && inputs.testar)
        run: |
          git config user.name "github-actions"
          git config user.email "actions@users.noreply.github.com"
          mkdir -p estado
          git add estado/
          if ! git diff --cached --quiet; then
            git commit -m "estado: tema usado"
            git pull --rebase
            git push
          fi
