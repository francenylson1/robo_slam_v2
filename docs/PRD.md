# PRD — Frota Mista v2 (o quê, para quem, com que meta)

> **Estado atual em poucas páginas.** O detalhe mora nos documentos citados;
> aqui não se copia, aponta-se. Atualizar este arquivo quando mudar uma meta,
> um requisito, uma decisão de produto ou o estado de uma fase.
> Última revisão: **13/11/2026** (porta estacionada; frota da V1 em 42 × 60; nova ordem de trabalho — ver o fim do §0).

---

## 0. Contrato da V1 (decidido pelo professor em 02/10/2026)

Ler antes de propor qualquer frente nova. Ideia nova = dizer a qual objetivo
abaixo ela serve, ou marcá-la como versão futura. Página da reunião:
https://claude.ai/artifact/6nsnY7JC3D1skCZw7fdrtK

**Objetivos da V1**

1. **Robô 1 (com Aurora) = o topógrafo.** Navega com estabilidade, indo e
   voltando de missões aos POIs escolhidos, e faz o mapeamento. **Um mesmo
   mapeamento gera os dois mapas:** o `.stcm` com que o próprio robô 1 navega
   e o mapa de referência com que os robôs sem Aurora se localizam.
2. **Robôs sem Aurora navegam com estabilidade com DOIS C1:** um a 22 cm (o
   bumper, que já existe) e outro a 1,45 m. Os dois juntos são o caminho, não
   há mais "plano B".
3. **Obstáculo não cancela a missão:** o robô **para, espera, fala e retoma**.
   - **Pausa e retoma:** obstáculo visto pelo C1 (pessoa, cadeira, mochila).
   - **Continua cancelando (e não retoma):** PARAR, E-Stop, joystick,
     watchdog, e as falhas do próprio robô: C1 sem dado, pose inválida,
     patinagem, "sem avanço" com caminho livre, bateria.
   - A desenhar antes de codar: tempo de caminho livre para retomar (~2 s,
     sem para-e-arranca); espera longa → fala de tempos em tempos e avisa o
     operador no painel, parado (não volta à base sozinho); ao retomar,
     replaneja de onde está.
4. **Painel gerencia ambientes e mapeamentos:** escolher o ambiente
   (pacote de ambiente, §7) **e** iniciar/salvar um mapeamento pelo painel,
   sem SSH.
5. **Bandeja sem sensor, protegida pela geometria.** Medida dele: a bandeja
   avança **5 cm em cada lateral** (52 cm no total), **começando a 47 cm do
   chão**; não avança na frente nem atrás. O C1 a 22 cm não a protege; quem
   protege é a margem das áreas proibidas, que precisa considerar o contorno
   com a bandeja (ver §6). Mesas no caminho precisam estar desenhadas como
   área proibida.

**Ordem de trabalho proposta:** (1) robô 1 estável (cancelamentos de 01/10,
pose velha) → (2) pacote de ambiente + painel → (3) pausa-e-retoma →
(4) robôs sem Aurora com os dois C1 (robô 2; C1 chegam ~10/10) →
(5) E-Stop físico e base nova, em paralelo conforme a bancada.

**Andamento (02/10, fim do dia):** objetivo 4 (painel gerencia ambientes e
mapeamentos) — Etapas A e B **feitas e aprovadas na sala** (ver
`docs/SESSAO_2026-10-02.md`); falta o corredor e a Etapa C (distribuição, com o
robô 2). Objetivo 2 — modo sombra do C1 começado (rastreador + replay); próximo:
ligar no robô. Objetivos 1 e 3 — ainda não começados nesta rodada.

**Nota de 20/10/2026 (altura do C1 de cima):** o "1,45 m" dos objetivos 2
acima vira **a altura da plaquinha do C1 de cima medida no robô 1** (~1,43 m,
logo abaixo do Aurora, que subiu para 1,49–1,50 m), padrão de toda a frota com
±1 cm. O robô 1 fica com os dois C1 permanentes: o de cima grava o mapa da
frota e fiscaliza (modo sombra); ele continua navegando pelo Aurora. Ver
`docs/SESSAO_2026-10-20.md` §6–7.

**Revisão de 13/11/2026 (decisões do professor; `docs/SESSAO_2026-11-13.md`):**

- **Os 10 robôs da V1 têm as mesmas dimensões do robô 1: 42 × 60 cm.** O
  redondo de Ø46 (`docs/v_2_redondo.md`) fica para uma versão futura.
- **Eventos da V1 acontecem num salão só, sem troca de sala.** A porta é uma
  situação do laboratório e uma habilidade extra.
- **Porta estacionada:** fica como está (sai de primeira; entra sem bater, com
  demora) e vira frente futura — travessia guiada pelos batentes vistos pelo
  C1. Sem novos ajustes no código atual.
- **Contornar obstáculo entra**, em duas etapas: primeiro parar, esperar,
  falar e retomar (item 3); depois contornar.
- **Ordem de trabalho a partir de 13/11:**
  1. pausa-e-retoma no obstáculo **e** falas (nome falado do POI, mais
     variedade, fala que muda com o tempo de espera);
  2. robô 2 com os dois C1, começando pela **calibração de robô novo pelo
     painel** (direção das rodas, sensores, BNO, força × velocidade, eixo de
     giro, posição dos C1), que grava no `/etc/frota.conf`;
  3. contornar obstáculo;
  4. vários robôs na mesma sala (um vê o outro e espera → regra de
     prioridade frente a frente → a Torre reserva passagens estreitas).

**Revisão de 19/11/2026 — o que o robô 2 ensinou (`docs/SESSAO_2026-11-19.md`):**

O robô 2, sem Aurora e com os dois C1, chegou às POIs P1, P2 e P5 a 4–7 cm.
Para isso foram precisos mapa medido na trena e ajuste mecânico do rodízio. Cada
robô novo vai ter diferenças desse tipo. Por isso o **módulo de calibração /
configuração de robô novo** (item 2 acima), pelo painel, gravando no
`/etc/frota.conf` e com bancada guiada, tem que oferecer:

| # | Ajuste | Por que (robô 2) | Como medir |
|---|---|---|---|
| 1 | **Direção das rodas e dos Hall** | provar que o comando E gira a roda E e conta no Hall E | robô suspenso, uma roda por vez (`scripts/bancada_rodas_suspensas.py`) |
| 2 | **Circunferência da roda** (`FROTA_RODA_CIRC_M`) | uma medida só (0,452) estava errada | 3 corridas de frente na trena, sem ré (o Hall não dá o sentido) |
| 3 | **Largura e comprimento do corpo** | robô 2 tem 50 cm; o sistema usa 42 → margem errada | trena; entra na margem do planejador e da missão |
| 4 | **Força × velocidade** (RETO/APROX) | igual ao robô 1 a 10% | `bancada_velocidade --sem-aurora` |
| 5 | **Puxada no reto (viés)** | o rodízio dianteiro fazia o robô puxar até a correção ficar no teto | reto de 2 m: mostrar a média (esq − dir) e o % no teto; orientar o ajuste mecânico (teste do papel: rodas de tração prendem a folha, rodízio solta, 1–2 mm acima); só depois, trim por robô |
| 6 | **Giro: força de arranque e pulsos** (`FROTA_GIRO_PCT`, `FROTA_GIRO_FINO_PCT`, `FROTA_PILOTO_PCT_INICIAL`, `FROTA_PILOTO_INERCIA_S`) | o robô 2 gruda e solta: pulsos de 5–8% rendem 0°, os de 12% passam 35–40° | bancada de giro 90° para os dois lados, repetida; achar a menor força que sempre arranca |
| 7 | **Eixo de giro e braço dos C1** | o pivô tira o centro do lugar 8–14 cm | bancada do pivô (como `AURORA_BRACO_M` no robô 1) |
| 8 | **BNO** (sentido, estabilidade) | convenção: direita + | girar à mão e conferir o sinal |
| 9 | **Bateria** (fator do divisor) | 1,105 no robô 2, a confirmar | multímetro |
| 10 | **Vigias por robô** (D5/D6, bitola) | o D5 deu alarme falso depois de um giro que patinou | valores vindos dos itens 6 e 7 |
| 11 | **Checklist mecânico** | rodízio sem mola: altura e giro livre; rodas sem roçar com peso | roteiro na tela, com foto |
| 12 | **Fixação do C1 de cima rígida** | em 02/12 o C1 estava preso na chapa com velcro autoadesivo e cedia com a mão (tubo e chapa firmes); em 03/12 passou a 4 parafusos, padrão da frota, sem velcro. Com o velcro, um aperto bastou para o totem a 6 m aparecer e sumir | empurrar o C1 com o dedo: não pode mudar a leitura (o painel mostra o totem ao vivo enquanto se empurra) |
| 13 | **Nível do FEIXE do C1 de cima** (não do corpo) | com o corpo do C1 na bolha o feixe saía 2,3° torto (subia para trás-direita); o calço de 2 mm na frente-esquerda passou do ponto. Em 03/12, já em parafusos (45 × 45 mm, porca em cima e embaixo): rosa deu ~0,6° (0,4–1,0°) descontando o robô pelo BNO, e a prova em 3-5 F e 10-3 F passou sem ajuste. **Robô 1 (03/12):** C1 fora da bolha → não via o totem no 3-5 F (5,7 m); nivelado na bolha nos 2 lados → 102/102 no 3-5 F e no 1-1 P, sem rosa | base do C1 com ajuste fino (3–4 parafusos); partir da bolha; rosa de rumos com um totem a ~4,6 m (8 direções × aberto / metade de cima tapada / metade de baixo tapada) → milímetros por parafuso; prova em 2 pontos de lados opostos (`scripts/bancada_totem.py`, `scripts/analisa_totem.py`) |
| 14 | **Altura do C1 de cima e frente → C1** | 1,456 m e 35,4 cm no robô 2; **1,438 m e 44 cm no robô 1** (C1 atrás do Aurora); a faixa dos totens e a conta da pose dependem disso | trena |
| 15 | **Setor de sombra do C1 de cima** (`C1_TOPO_SOMBRA_DEG`) | fixo em (348, 20) no settings, mas o robô 2 não tem tubo na frente: descarta 32° à toa. **Robô 1:** o suporte do Aurora tapa ~353°–13° (ecos a 0,10 m, q ~53); com o totem à frente (1-1 F) o robô 1 é cego | uma volta parada: onde o próprio robô aparece (ecos a < 0,3 m); gravar o setor por robô; avisar que totem à frente não serve nesse robô |
| 16 | **Zero de inclinação do BNO e apoio do rodízio** | 2 mm sob o rodízio = 0,9° = feixe 7 cm mais alto/baixo a 4,4 m; na base do robô 2: pitch −0,50°, roll +0,44° (02/12) e roll 1,19 (03/12, mesma marca: muda com o giro do robô na marca — tomar o zero **a cada dia**). Robô 1 lê roll 6,6° (montagem/zero diferente). Sinal conferido em 03/12: apertar a traseira faz o roll CAIR (roll cai = frente sobe). Não é robô "manco" (teste de apertar frente/trás: folga ~0,1°). Carga fora do centro (10 kg) faz o rodízio ceder 0,8° | tomada parada na base (grava o zero); conferir a inclinação F × P num ponto plano; conferir o sinal apertando a traseira |
| 17 | **Qualidade da fita no C1 de cima** (limiar) | fita 40–54, parede ≈ 40 − 3·d(m); cada unidade de C1 pode marcar diferente. **03/12: robô 1 × robô 2 nos mesmos pontos: 0–3 de diferença → um limiar único serve** (base 51 × 49–50; 6-2 50 × 53; 6-4 47 × 48–50; 8-3 49 × 50; 3-5 42 × 41–45; 1-1 P 42 × 44) | 10 s diante de um totem a 2 m e a 5 m; o sol na lateral do robô tira ~7 de qualidade (03/12): conferir com e sem sol |
| 18 | **Faixa dos totens da frota: 50–60 cm** (decisão de 03/12) | com 40 cm a folga a 8 m é −1,2° / +1,7° e o feixe já sobe ~1° (cone do C1): sobra ~0,5° para o C1 torto + piso. Com **50 cm (1,25–1,75 m)** a folga vai a −1,5° / +2,1°; com **60 cm (1,22–1,82 m)** a −1,7° / +2,6° | a rosa do item 13 aceita o C1 até **~1° (faixa de 50)** ou **~1,5° (faixa de 60)**, em vez de ~0,5°: na maioria dos robôs basta bolha + prova em 2 pontos, sem mexer nos parafusos. O protótipo de 40 cm fica como está: **nada precisa ser refeito** (os testes valem; a faixa maior só dá folga) |
| 19 | **Regra do falso refletor por robô** (`scripts/falso_refletor.py`) | T3/T4 (03/12): colete, placa de alumínio e celular dão q 52–56 (= totem); a FORMA separa todos menos o colete a 4 m; pessoas e colete só fazem o totem sumir | conferir com o C1 do robô: largura 20–62 cm, n ≥ 3, q ≥ 32, pontos contínuos, contorno do meio octógono, d ≥ 0,5 m; o LUGAR (≤ 30 cm de um totem do mapa) fecha o colete. Uma volta parada na sala lista os falsos refletores fixos do ambiente |
| 20 | **Energia da Pi** | a Pi do robô 2 caiu por falta de energia 2× em 2 dias (02/12 18:48, 03/12 ~10:00): journal termina seco. **Causa (04/12, professor): bateria descarregada; o painel estava desligado e ninguém viu a carga.** Não é defeito elétrico → falta um alarme de bateria que não dependa da tela | checklist elétrico: tensão da bateria sob carga, conector da Pi, fonte/conversor; ver no journal se o último boot terminou seco |
| 21 | **BNO sem o serviço** (ferramentas de bancada) | no robô 1 o `bno_reset.ligar_energia` falha ("Cannot determine SOC peripheral base address": RPi.GPIO clássica na Pi 5) → bancada sem inclinação | o calibrador liga o BNO pela mesma biblioteca do serviço (rpi-lgpio) ou roda com o serviço dono do GPIO |
| 22 | **Prova final: localização parado (Nível 0) + ida e volta** | o C1 de cima dos dois robôs mudou de fixação/nível depois que os mapas foram feitos | 4–5 marcas na trena, pose do localizador × trena; ida e volta P1 → base; só depois liberar missões |

A ordem acima é a da bancada: cada passo usa o resultado do anterior. Os itens
12 a 17 entraram em 02/12/2026, nos testes do totem (`docs/SESSAO_2026-12-02.md`); 18 a 22
em 03/12/2026 (`docs/SESSAO_2026-12-03.md`). A proposta de como o calibrador funciona está em
`docs/CALIBRADOR.md`.

**Antes da calibração: preparar o cartão SD (decidido em 19/11).** Hoje isso é
manual. No robô 2 (17/11) foi feito por SSH:
- sem desktop (`multi-user.target`), hostname, IP fixo e Wi-Fi;
- `enable_uart` e `usb_max_current_enable`, journald persistente, sudo sem senha;
- clone do v2 e `.venv`, instalação do `frota-robo` (só esta parte tem script,
  `scripts/install_service.sh`).

Isso levou meia manhã, e o Wi-Fi falhou no primeiro boot. Para os 10 robôs:

1. **Cartão-mestre:** uma imagem com o sistema, o v2, os serviços e os ajustes da
   Pi. Ela é copiada para cada cartão.
2. **Primeiro boot:** um script pergunta só o que é de cada robô (nome, número,
   IP), grava a identidade e o `/etc/frota.conf` inicial, e sobe o serviço. Uns
   10 minutos por robô, sem digitar comando.
3. **Depois:** a calibração pelo painel (tabela acima), que depende da mecânica
   de cada robô.

Quem prepara os cartões não precisa saber Linux, e quem calibra não precisa
mexer no cartão. Entra na fila junto com o módulo de calibração, sem mudar a
ordem atual.

**Fora da V1 (versões seguintes):** porta por sensor; missão com 2 ou mais
POIs; C1 na diagonal; mapa 3D na navegação; odometria pelas rodas; formato
redondo Ø46.

---

## 1. O produto

**Frota de 10 robôs garçons** sobre motores de hoverboard, do projeto **Aluno
Maker Digital** (Prof. Francenylson, CRE Recanto das Emas / DF), para uso
**educacional e em eventos**, com foco em **inclusão**: alunos cadeirantes
conduzem robôs assistivos.

- **Duas versões funcionando juntas:** **autônoma** (navega sozinha até um POI)
  e **assistiva** (o aluno conduz pelo joystick). Quantos robôs em cada uma
  **não é requisito** (decisão de 23/09).
- **Um só Slamtec Aurora** (no robô 1). O mapa e os POIs são compartilhados;
  a **localização não**: robô sem Aurora hoje é assistivo
  (`docs/FASE4_ARQUITETURA_FROTA.md`). Na V1 ele passa a se localizar com
  dois C1 (22 cm + 1,45 m) no mapa feito pelo robô 1 (§0).
- **Offline-first**, Python puro, sem ROS, interface web (Flask), sem nuvem.
- Eventos de **~4 horas**: a voz tem que ser variada e o robô confiável sem
  ninguém mexendo em código.

## 2. Quem usa

| Quem | O que faz | Onde |
|---|---|---|
| **Operador** (professor/equipe) | localiza o robô na fita, desenha áreas e POIs, manda "vá até o POI X" / "Voltar para a base", para tudo | dashboard com login (`/`, `/mapa`); Torre (`:5100`) |
| **Aluno** (inclusive cadeirante) | conduz o robô assistivo | joystick PG-9076 (2.4 GHz) |
| **Público do evento** | é servido; vê o rosto e ouve a voz | tela de 7" (`/rosto`, pública, sem controles) e 15,6" (vitrine) |
| **Supervisor** (durante autônomo) | joystick na mão e alguém no PARAR | — |

## 3. Requisitos que não se negociam

1. **Regra de Segurança Nº 0:** teto de **15%** de potência; **≥ 20% →
   Emergency Stop**. Na missão, teto de **12%**. Testada em toda regressão.
2. **Parar sempre vence:** `/api/stop` **fora do login**; PARAR, E-Stop da
   Torre, joystick e watchdog cancelam a missão, e ela **não retoma**.
   **Mudança de 02/10 (§0, item 3):** o bumper que vê um **obstáculo**
   passa a **pausar** a missão (para, espera, fala, retoma), e não mais a
   cancelar. Até a pausa ser desenhada, testada e entregue, o código atual
   (bumper cancela) continua valendo. O bumper **sem dado** continua
   fail-closed e cancela.
3. **Fail-closed onde a segurança depende:** LIDAR sem dado = robô bloqueado;
   pose inválida em missão = para. **Fail-soft** onde é só informação (BNO no
   assistivo, bateria sem sensor).
4. **Honestidade da tela e da voz:** telemetria parada fica **visível e
   calada**; a missão **não diz "chegou"** fora da tolerância; cada situação
   tem a **sua** fala (nada de "estou preso" quando só parou perto).
5. **Só "vá até o POI X"** vem pela rede — nunca velocidade nem direção.
6. **O v2 é o dono do robô**; a régua é excelência, não "funciona".

## 4. Não-objetivos (por decisão)

- ROS, PyQt, nuvem, síntese de voz em operação (o Piper leva ~4 s por frase na
  Pi 5: as falas são geradas na bancada e versionadas).
- **Mapa 3D** para a navegação, até a versão 2D + áreas proibidas estar estável
  (28/09): o 3D do estéreo tem ruído e "tampo liso vira buraco".
- Detecção de obstáculo ao vivo pelo Aurora (só um robô o tem — 25/09).
- Na V1 (02/10; revisto em 13/11): missão com 2+ POIs, C1 na diagonal,
  sensor para a bandeja, porta por sensor (§0). Contornar obstáculo passou a
  entrar, depois da pausa-e-retoma.

## 5. Fases e gates

| Fase | Gate | Estado (30/09) |
|---|---|---|
| 1 Percepção | sensores lendo, loop 50 Hz < 5 ms | ✅ provado no hardware |
| 1.5 Blindagem | fail-closed, watchdog, systemd | ✅ 21/09 |
| 2 Interface | dashboard 4 tamanhos, auth, rosto, voz | ✅ 22/09 |
| 2.5 Torre | 2+ robôs na tela, E-Stop geral | software ✅ em MOCK; falta prova com 2 robôs |
| 3 Chassi | reta 2 m | ✅ 22/09 — 2,1 cm/m com a malha de rumo |
| **4 Autônomo** | **30 min atendendo chamadas sem colisão, com o assistivo funcionando junto; ADS1115 ligado** | **em andamento** — 1º autônomo 29/09; base 3/3 ≤ 3 cm em 30/09 |
| 5 Piloto | golden image, QA por unidade, 1 dia real sem intervenção | ⬜ |

Detalhe: `README.md` e `docs/PROPOSTA_PRODUCAO_COMERCIAL.md`.

## 6. O que falta para o gate da Fase 4

- **E-Stop físico** (deixa de ser opcional antes dos 30 min) — desenho em
  conversa; atenção: `BREAK=HIGH` solta a roda.
- **Base nova** — desenho decidido em 05/10 (`docs/SESSAO_2026-10-05.md`):
  1 rodízio na frente e 1 atrás (250 mm do eixo) com molas, 3 montantes de aço
  amarrados contra o balanço (85% dele está na ligação corpo–base, medido).
  Medição do "antes" feita (`scripts/bancada_inclinacao.py`); falta fabricar
  e medir o "depois".
- "Costura" no reto (medir de novo depois do pivô), telas (7" sem EDID),
  tela do robô e botão da Torre para a missão, mapa da frota na Torre.
- **Camada 3 = bandeja, sem sensor (02/10).** Com 5 cm em cada lateral, o
  canto mais distante passa de 36,6 cm (só a base, 21 × 30 cm do centro) para
  **39,7 cm** (26 × 30 cm). Com `NAV_MARGEM_M = 0,50`, a folga para o erro de
  localização cai de 13,4 cm para **10,3 cm** (o Aurora erra 5–8 cm na sala).
  Decidir se a margem muda; a batida de 01/10 às 16:36 (aba da bandeja numa
  mesa) entra nessa análise.
- **Pausa no obstáculo** (§0, item 3): conversa de desenho → harness → código.

## 7. Decisões de produto em aberto

| Tema | Pergunta | Onde |
|---|---|---|
| Missão com 2+ POIs | **02/10: fora da V1.** Na V1 o operador manda um POI por vez. Perguntas para depois: como espera em cada POI; quem define a ordem; volta à base no fim? | `docs/SESSAO_2026-09-30.md` §1 |
| Outro ambiente | **DECIDIDO em 01/10/2026 (professor): ENTRA NO PROJETO.** O operador escolhe em qual ambiente o robô vai navegar; cada "pacote de ambiente" tem mapa `.stcm` (+ sha), planta, fita, áreas proibidas, POIs e o mapa de referência para os C1. Hoje existem dois mapas: sala (`lab_metade_20260925`) e corredor (`corredor_20261001`, mapeado em 01/10). **02/10:** desenho APROVADO (página https://claude.ai/artifact/3cqZvZGfP4wXKzLiudAaUJ): página "Ambientes" no dashboard do robô 1; troca recusada com missão/editor/andando/mapeamento e aplicada REINICIANDO o serviço; fita física por ambiente; mesmo evento = mover áreas, evento novo = mapear de novo; arquivar, não apagar. **Etapa A (escolher/trocar + migração) feita em software** (`slam/ambientes.py`, `scripts/migrar_ambientes.py`, harness fase 4 seção 19); falta a prova na Pi. Etapa B: mapear pelo painel (gera .stcm, planta, mapas dos C1 a 1,45 m e 22 cm) + medir fita. Etapa C: distribuição (robô 2) | `docs/SESSAO_2026-09-30.md` · `docs/SESSAO_2026-10-01.md` T8 |
| Robôs sem Aurora | **DECIDIDO em 02/10 (§0, item 2): os DOIS C1, a 22 cm e a 1,45 m.** Histórico: caminho escolhido em 30/09: C1 a 22 cm + mapa gravado pelo próprio C1 no robô 1 (o Aurora é o topógrafo).** Teste offline: ~5 cm. Câmera e marcas no teto descartadas pelo professor; Aurora em todos inviável (~US$ 4.000 cada). Plano B: 2º C1 no topo a 1,45 m (US$ 69). **01/10:** a simulação do C1 a 1,45 m no mapa do Aurora deu ~2 cm (otimista: mundo = mapa); o laser real do Aurora passou a ser gravado (`a145`) para a medida de verdade, inclusive 22 cm + 1,45 m juntos. **01/10 tarde, dados reais:** laser do Aurora rebaixado a um C1 (275 pts, 8 m + ruído) localiza a **~5 cm** num mapa montado com as voltas do próprio Aurora (contra a planta de 29/09, ~10 cm — desvio da planta, não do C1). Recomendação: caminho principal = Aurora mapeia, C1 a 1,45 m navega. Falta: corredor, C1 real a 1,45 m (mudança física), gente na altura do peito, o desenho, a construção e a prova no robô 2 | `docs/SESSAO_2026-09-30.md` §11 · `docs/SESSAO_2026-10-01.md` |
| Robô 2 | o C1 único fica no robô 1; empréstimo em janela combinada; chegam mais em ~10 dias | `docs/SESSAO_2026-09-30.md` §1 |
