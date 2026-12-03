# Calibrador de robô novo — proposta (03/12/2026)

A lista do que medir está no `docs/PRD.md` §0, itens 1 a 22. Este documento propõe **como**
o calibrador funciona. Ainda não foi aprovado pelo professor: é a base para discutir.

## Ideia em uma frase

Um **roteiro guiado no painel do robô** que leva quem monta o robô (o professor ou um aluno)
pelos 22 itens, na ordem da bancada. Em cada passo ele **mede sozinho** o que dá para medir,
**diz se passou**, grava o valor do robô e só então libera o passo seguinte. No fim sai um
**relatório** e o robô fica liberado para missões.

## Princípios (vindos dos erros já pagos)

1. **Um passo por vez, com critério escrito antes** (feedback "uma mudança por vez" e
   "definir o problema antes de testar").
2. **O calibrador mede; a pessoa só posiciona.** Nada de ler número na tela e digitar,
   exceto o que só a trena dá (altura do C1, frente → C1, largura do corpo).
3. **Comparar sem corte e uma variável por vez.** Em 03/12 o sol e um corte em qualidade 40
   me fizeram concluir errado que a carga inclinava o C1. O calibrador guarda o cru e mostra
   a mediana, não só "passou/não passou".
4. **Grava por robô, com data.** Valores no `/etc/frota.conf` (o que o serviço já lê) e um
   `calibracao.json` com o histórico (valor, data, quem, o cru da medida).
5. **Diz quando refazer.** Uns itens valem para sempre (circunferência da roda); outros a
   cada dia (zero do BNO na base) ou a cada mexida (nível do C1 depois de mexer no suporte).

## Fluxo (5 etapas)

| Etapa | Itens do PRD | O que a pessoa faz | O que o calibrador faz |
|---|---|---|---|
| **A. Mecânica e elétrica** | 11, 12, 20 | segue o checklist com fotos: rodízio, rodas, C1 em parafusos (sem velcro), conector da Pi | mostra o totem/parede ao vivo enquanto a pessoa empurra o C1 com o dedo (não pode mudar); lê a tensão da bateria sob carga e o journal (último boot terminou seco?) |
| **B. Sensores** | 1, 8, 9, 21 | levanta o robô, gira uma roda por vez; gira o robô à mão; mede a bateria no multímetro | confere a roda e o Hall de cada lado, o sinal do BNO (inclusive "apertar a traseira faz o roll cair"), o fator da bateria; liga o BNO pela biblioteca certa |
| **C. Geometria** | 3, 7, 14, 15 | mede com a trena: largura e comprimento, altura do C1, frente → C1 | uma volta parada acha a sombra do próprio robô (ecos < 0,3 m) e grava o setor; bancada do pivô para o braço dos C1 |
| **D. Feixe e fita** (precisa de 1 totem) | 13, 16, 17, 18, 19 | nivela o C1 na bolha; põe o robô na base e em 2 pontos de lados opostos; tapa metade da faixa quando pedido | grava o zero do BNO na base; faz a prova em 2 pontos (totem visto e em que metade da faixa); se falhar, faz a rosa e devolve **milímetros por parafuso** (45 × 45 mm); confere o limiar da fita e lista os falsos refletores fixos da sala |
| **E. Movimento e prova final** | 2, 4, 5, 6, 10, 22 | põe o robô na trena e nas marcas | 3 corridas de frente (circunferência), força × velocidade, puxada no reto, giro de 90° para os dois lados, vigias; no fim, **Nível 0** (pose × trena em 4–5 marcas) e ida e volta P1 → base |

Tempo estimado por robô: ~2 h na primeira vez (A–E), ~10 min por dia (zero do BNO + prova
em 1 ponto), ~20 min depois de mexer no C1 (D).

## O que já existe para reaproveitar

- `scripts/bancada_totem.py`: grava cada volta com qualidade e inclinação; comando por arquivo.
- `scripts/analisa_totem.py`: centro do totem contra a trena.
- `scripts/falso_refletor.py`: a regra da forma (item 19).
- A conta da rosa (inclinação do C1 descontando o robô pelo BNO), hoje um script avulso na
  Pi do robô 2 (`~/rosa.py`): virar módulo.
- `bancada_velocidade`, `bancada_giro`, `bancada_rodas_suspensas` (etapas B e E).
- O painel web do robô (onde o roteiro aparece) e o `/etc/frota.conf` (onde os valores ficam).

## Perguntas para o professor

1. O calibrador roda **no painel do próprio robô** (tela dele) ou num celular/PC na rede?
2. Quem vai calibrar os 10 robôs: o senhor ou alunos? Isso muda o nível de explicação na tela.
3. Um **totem de calibração** fixo na sala (o protótipo atual) basta, ou cada escola terá o seu?
4. O que fazer quando um passo não passa: travar o robô (não sai em missão) ou só avisar?

## Respostas do professor (03/12, fim do dia)

1. **Onde roda:** "em qualquer lugar". → Página web servida pelo próprio robô (o painel já
   existe): abre na tela do robô, no celular ou no PC da mesma rede, sem custo a mais. O
   celular é o melhor para os passos em que a pessoa fica junto do robô.
2. **Quem calibra:** o professor calibra ~2 robôs; os **8 restantes, os alunos**. → Textos
   simples, foto em cada passo, critério automático (o aluno não interpreta número),
   relatório final para o professor revisar.
3. **Totens:** ele pensa em **pelo menos 4 totens** na sala de calibração. → Com 4 totens em
   volta, o robô parado num ponto vê 4 direções de uma vez: a rosa sai de 1–2 tomadas, sem
   girar o robô (hoje foram 24), e a prova em lados opostos fica automática. Os mesmos 4
   servem para provar a pose só pelos totens (T7). Cuidados: disposição irregular (não
   simétrica), 2–6 m dos pontos de calibração, fora do sol das janelas e longe de falsos
   refletores (armário de ferramentas).
4. Pendente: travar o robô ou só avisar quando um passo não passa (minha sugestão: travar as
   missões até passar, com o professor podendo liberar).
