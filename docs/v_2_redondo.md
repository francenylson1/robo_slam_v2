# Projeto v_2_redondo — formato do robô da frota (robôs 2 a 10)

> Conversa inicial de 16/10/2026 com o professor, só para analisar possibilidades.
> **Nenhum código foi alterado por causa dela.** O robô 1 continua 42 × 60 na V1.
> **13/11/2026 (professor): os 10 robôs da V1 serão 42 × 60, iguais ao robô 1.
> Este formato redondo fica para uma versão futura.**
> Página com os desenhos em escala e as contas: https://claude.ai/artifact/WL98NFgysqW6N4aMZQCDVK

## Decidido pelo professor (16/10/2026)

| Item | Decisão |
|---|---|
| Formato | **Redondo, Ø46 cm**, 1,40 m de altura, rodas de hoverboard no centro (pivô no centro) |
| Portas | Menor porta medida **80 cm** (maior 90). Ø46 → margem do planejador ~0,36 m → exige 72 cm; sobram 17 cm de cada lado do robô |
| Coluna | **Uma** coluna de aço **30 × 60 × 2 mm** (ou dois 30 × 30 × 2 soldados **em fila**), face estreita (30) virada para o C1, **a 8 cm da borda da frente** |
| C1 a 22 cm | Nos 8 cm à frente da coluna. Sombra da coluna **~41° para trás**, C1 vê **~319°** (aceito) |
| Bandejas | **Atrás** da coluna, braços soldados nela, abertas para os lados e para trás; ~42 × 29 cm; **1 prato raso (26–27 cm) + 2 copos** por andar; alturas **50 / 78 / 106 cm** (para testar com alunos cadeirantes) |
| Cabeça | A **tela de 7" que ele já tem** (acabamento pronto), no topo da coluna, inclinada ~10–15° para baixo. Indispensável em todos |
| Topo | C1 de 1,45 m (robôs sem Aurora) ou Aurora (robô 1) sobre a cabeça, ~12 cm à frente do centro → corrigido no software pela medida do braço |
| Tela 15,6" | Só na variante **vitrine**: **em pé** (22 × 36 cm) na frente da coluna, de 70 a 106 cm; não perde bandeja |

## Proposto e ainda não decidido

- **Pé da coluna:** chapa de aço 6–8 mm, 20 × 20 cm, 4 mãos-francesas soldadas **abaixo de 18 cm** (fora do plano do C1), 4 × M8 numa travessa transversal de aço da base. Cabos por dentro do tubo. (Em 05/10, 85% do balanço estava na ligação corpo–base, por isso este ponto é o mais importante.)
- **Rigidez estimada do 30 × 60 × 2:** 8–10 Hz para o lado e 14–17 Hz na freada (o topo de hoje balança a 2,3–2,9 Hz); o peso das bandejas atrás inclina a coluna ~0,1°.
- **Bandeja:** forro removível dentro de uma borda de 15 mm, com tapete de silicone; braço fixo soldado.
- **Faixa do C1 (18–27 cm):** aberta, sem acrílico/policarbonato na frente do laser; nada além da coluna e do C1 atravessa a faixa.
- **Visual:** casca branca fosca sem parafuso aparente, capa da coluna acima de 27 cm, anel de LED de estado na borda da base (verde andando, âmbar esperando, vermelho parado), filete de luz nas bandejas.
- **Rodízios:** 2 (frente e trás, a 18,5 cm do centro) com o módulo de mola da base nova.
- **Equilíbrio:** coluna, rosto e 15,6" puxam o peso para a frente → baterias atrás das rodas; conferir com balança sob cada rodízio.
- Quantos robôs serão vitrine: em aberto.

## Por que esses números (resumo das contas)

- Ø36 descartado: a 15,6" não cabe, mal cabem rodas e bateria, tomba com ~2 kgf no topo, altura/base 3,9.
- 40 × 40 descartado: giro de 57 cm, as quinas varrem; o redondo gira dentro do próprio corpo.
- Ø46 com 2 rodízios: tomba com ~2,6 kgf empurrando no topo (hoje 2,8); o apoio é um losango, e é por isso que os 60 cm de comprimento de hoje quase não ajudam para o lado.
- 2 pratos rasos lado a lado pedem bandeja ≥ 56 cm, o que não passa com segurança numa porta de 80. Por isso 1 prato por andar, 3 andares.
- Coluna 40 × 40 a 8 cm: sombra ~53° (307°). 30 × 60 a 11 cm com robô Ø48: ~336° (alternativa não escolhida).

## O que NÃO muda

- Alturas dos lasers **22 cm e 1,45 m** iguais na frota inteira (os mapas de referência dos C1 dependem disso).
- Robô 1 segue 42 × 60 com a base nova de 05/10 enquanto durar a V1.

## Antes de fabricar (quando for retomado)

1. Maquete 1:1 de papelão (disco de 46) empurrada pelas portas e corredores.
2. Desenhar a base com as medidas reais da bateria, placas, Pi, step-down e bateria do Aurora.
3. Teste offline 300° × 320° × 360° com o laser do Aurora gravado (`a145`), para medir o ganho de localização.
