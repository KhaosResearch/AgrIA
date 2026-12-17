# rag_eval_set_v2 — Changelog de regeneración (15-dic-2026)

## Por qué existe v2

El eval set original (`rag_eval_set.jsonl`, v1) contenía `reference_answer` con hechos
**que no existen en la KB de producción**. Verificado empíricamente, no por opinión:

- La KB Chroma (`db`, colección `cap_regulations`) contiene **104 chunks**:
  40 × `230306_pmf4-ecorregimenes_v4.md`, 36 × `220930_nota_aclaratoria_aplicacion_eco_regimenes.md`,
  19 × `classification.json`, 9 × `260519_NOTA_WEB_EERR_SEGUNDO_SALDO_C2025.md`.
  Los PDFs del directorio NO están ingeridos.
- Búsqueda término a término sobre los 104 chunks (`kb_probe.py`): `denegaci`=0,
  `sancion`=0, `30%`=0, `dos especies`=0, `penaliz`=0, `no conformidad`=0,
  `15 de mayo`=0, `30 días`=0, `cooperativa`=0, `teledetecc`=0, `in situ`=0,
  `carga animal`=0 (el corpus dice "carga ganadera"), `agricultor activo`=0,
  `ecológico`=0, `subsanar`=0, `deficiencia`=0, `requisicion`=0.
- Consecuencia medida: `context_precision` de la p-series ≈ 0.12 (vs q-series ≈ 0.67)
  con hit@20 = 1.0 — el retrieval encuentra el fichero correcto, pero el judge
  chunk-a-chunk no puede validar referencias que citan disposiciones inexistentes.

**v2 no altera el sistema ni las métricas: alinea el dataset con lo que el sistema
realmente puede saber.** Un agente de producción solo puede responder desde su KB;
un eval set con referencias no groundeadas mide alucinación del dataset, no del sistema.

## Regla de regeneración

- Mismos 30 ids, mismo esquema `{id, lang, question, reference_answer, relevant_sources}`.
- Cada `reference_answer` de v2 está escrita **exclusivamente con hechos presentes en
  los chunks de la KB**, con las cifras exactas del corpus (tramos, %, fechas, coeficientes).
- `relevant_sources` = solo ficheros `.md` cuya ingesta contiene el grounding
  (convención v1; `classification.json` está en la KB pero no se cita como fuente de eval —
  su contenido de tarifas solapa con la tabla de `260519`).
- Las preguntas regeneradas mantienen el registro procedimental (p-series) o factual
  (q-series) y la dificultad, pero son respondibles desde la KB.

## Casos CONSUNTADOS (10) — grounding verificado en v1

| id | grounding |
|---|---|
| q001 | P.1.2 (230306) / nota aclaratoria: adhesión voluntaria |
| q002 | P.1.6: complemento plurianualidad 25 €/ha P4/P6 |
| q003 | P.2.3/P.2.5: rotación 50% → 25% si >25% plurianuales o agroclima adverso |
| q004 | 260519: anticipo 70%, 16-oct → 30-nov |
| q005 | 260519: saldo 1-dic → 30-jun |
| q007 | 260519 tabla: regadío peninsular ≤25 → 141,742439; >25 → 99,219707 |
| q008 | P.1.3/P.1.4 + 220930: combinación de prácticas, un pago por hectárea |
| q009 | P.2.6: <10 ha → rotación o diversificación 2 cultivos, principal ≤75% |
| q010 | 260519:13 + tabla (col. complemento): SD y cubiertas vegetales/inertes |
| p008 | P.1.6 + 260519:13: plurianualidad voluntaria, ayuda base con la práctica |

## Casos REGENERADOS (20) — problema encontrado en v1 y grounding de v2

| id | Problema en v1 (evidencia: 0 chunks si no se indica) | v2 grounding |
|---|---|---|
| q006 | **Error factual contra la tabla**: dice "49,27 €/ha en el tramo 1 insular"; 49,27 es el tramo 2 insular (>95 ha). Tramo 1 insular = 57,926 €/ha | 260519 tabla Pastoreo Mediterráneos: peninsular ≤95 → 35,92; insular ≤95 → 57,926; insular >95 → 49,27 |
| p001 | "denegación… sanciones administrativas" → `denegaci`=0, `sancion`=0 | P.1.8 (reducciones/exclusiones según normativa PAC) + P.5.6 (carga ganadera) |
| p002 | "30% de cobertura vegetal residual" → `30%`=0 | P.2.15-P.2.19 + 220930:48-49: SD sin arar ≥40% superficie, rotación de dicha superficie con flexibilidades P3, labores verticales excepcionales, verificación por restos de cosecha |
| p003 | Compatibilidad con agricultura ecológica → `ecológico`=0 | P.1.3/P.1.4: solicitud en SU por parcela/recinto SIGPAC; un ecorregimen/práctica por hectárea; importe igual dentro del ecorregimen |
| p004 | "dos especies… cobertura viva >20%" → `dos especies`=0 | P.4.3-P.4.6 + 220930:81-88: cubierta viva ≥4 meses (1-oct → 31-mar), espontánea o sembrada, anchura mínima, reducción del periodo por CCAA/autoridad, fitosanitarios permitidos, mantenimiento excepcional |
| p005 | "no hay límite máximo absoluto… se aplica automáticamente" no está en el corpus | P.1.5 (cálculo por hectárea, varía por tipología, IU indicativos ajustables) + tabla 260519 (tramos) + complemento 25 €/ha |
| p006 | "coeficiente de penalización" → `penaliz`=0, `no conformidad`=0 | P.1.8 (reducciones/exclusiones) + P.3.6 y anexo I ejemplo 3 (220930:145-147): compensación secano/regadío 1,75 (7/4) y 0,57 (4/7) |
| p007 | "registros de carga animal, fechas, mapa, actas" → `carga animal`=0 (es "carga ganadera"), sin documentación de pastoreo en corpus | P.5.3-P.5.6 + 220930:71-74: carga mínima/máxima por ha y tipo de ganado, 120 días → 90 flexibilidades, UGM/ha, incumplimiento → reducciones/exclusiones |
| p009 | "la diferencia suele rondar los 10-15 €/ha" **contradicho por la tabla**: llanos tramo 1 = 59,12 peninsular vs 99,12 insular → 40 €/ha | Tabla 260519 (llanos 59,12/99,12; pendiente media peninsular 110,56) + P.4.2 (varía por pendiente) |
| p010 | "plazo de modificación hasta el 15 de mayo" → `15 de mayo`=0 | P.1.9 + 220930:92-104: derogaciones BCAM 7/8 en 2023, no modifican línea de base; rotación media plazo 2021-2024; reglas 7%→3% / 4% |
| p011 | Definición de "tierra de cultivo" excluyendo praderas/barbecho técnico → no está en corpus | P.2.7 (plurianuales fuera del cálculo; ejemplo alfalfa 10/100 ha) + P.2.10/P.2.11 (barbecho ≤20%, excepciones 40% por pluviometría ≤400 mm o fuerza mayor, +10 pp barbecho semillado) |
| p012 | "condición de agricultor activo" → `agricultor activo`=0 | P.2.8/P.2.9 + 220930:45,50: especies mejorantes ≥10% (leguminosas ≥5%), listado completo, abonado en verde |
| p013 | "el principal no puede superar el 75%" como regla general — **destripado**: el 75% solo aplica como alternativa <10 ha (P.2.6); la regla general es rotación 50% (P.2.3) | P.1.7 + P.2.12 + P.2.19: verificación sobre el conjunto de parcelas por práctica; controles SU + terreno + facturas/fechas; SD por restos de cosecha + fotos geoetiquetadas + cuaderno |
| p014 | "recargo por superficie <5 ha" → sin grounding | P.3.3/P.3.4 + P.1.9: P5 = 7% secano / 4% regadío+y permanentes / 3% arroz; adicionales a BCAM 8 (4% → 3% si se alcanza 7%) |
| p015 | "control documental vs in situ por práctica" → `teledetecc`=0, `in situ`=0 | P.5.11-P.5.14 + 220930:155-165: P2B 60 días improductivos jun-ago + cortes por altitud; P2A 7% sin segar 1-ene → 31-ago; solo una de las dos por hectárea de siega; sin pastoreo/fertilizantes/fitosanitarios en P2 |
| p016 | "el anticipo incluye el complemento" no está afirmado en el corpus | 260519: anticipo 70% del importe total (16-oct → 30-nov); art. 126 NO aplica al IU provisional del anticipo; complemento 25 €/ha íntegro a titulares con compromiso |
| p017 | "se paga automáticamente en la liquidación, no es necesario modificar" no está en el corpus | 260519: mecanismo art. 126 = traspaso de asignación para garantizar mínimo IU tramo 1 planificado + 70% IU tramo 2 planificado; condición de insularidad Baleares con IU diferenciados |
| p018 | "4% de la explotación en elementos de biodiversidad (setos, charcas) para Pastoreo" **destripado**: el 4% de P5 es regadío/permanentes; setos/charcas salen en el anexo II de P5; P1 (pastoreo) no exige elementos de biodiversidad | P.3.5 + anexo II (220930:172-187): barbecho biodiversidad 1,5; márgenes 12 m²/m; setos 10 m²/m; árbol aislado 30 m²; charcas 1,5; muros 2 m²/m; no productivos con siega/pastoreo de mantenimiento fuera de períodos sensibles |
| p019 | "cooperativa solicita en nombre de socios" → `cooperativa`=0 | P.3.3 (arroz 3% sustituible por gestión de lámina de agua) + P.3.6/P.3.7: 3% sobre conjunto de arroz; nivelación anual, siembra en seco con inundación 30-45 días, secas intermitentes, caballones; CCAA fija condiciones y permanencia |
| p020 | "30 días naturales para subsanar" → `30 días`=0, `subsanar`=0, `deficiencia`=0 | P.4.9-P.4.12 + 220930:84-85: restos triturados y distribuidos uniformemente, anchura mínima; pueden proceder de otras parcelas de la misma explotación; fitosanitarios no permitidos salvo excepción sanitaria por plaga; flexibilidades CCAA |

## Cómo usar v2

```bash
# run completo (mismo harness, mismo judge, mismo TOP_K=20 — solo cambia el dataset)
EMBEDDINGS_MODEL=bge-m3 PYTHONPATH=. .venv/bin/python -m src.benchmark.llm.rag.eval_rag \
    --model Qwen4-35B-A3B --set src/benchmark/llm/rag/rag_eval_set_v2.jsonl
```

- v1 se conserva intacta en `rag_eval_set.jsonl` para la comparación antes/después
  (la matriz de confusión `cp_confusion` está midiendo v1 ahora mismo).
- Comparabilidad: mismo modelo, mismo judge (self-judge Qwen4-35B-A3B, limitación
  declarada), mismos embeddings de métrica (bge-m3), mismo TOP_K. Lo único que cambia
  es el contenido del eval set — que es exactamente la variable que se está auditando.
- Esperado (hipótesis falsable): CP y AC suben de forma meaningful en la p-series;
  AR sigue penalizando elaboración por diseño (no cambia el mecanismo de la métrica).

## Pendiente de verificación empírica

- `cp_confusion.py` (re-run en cola tras el VLM) dará los veredictos de grounding por
  caso sobre **v1** + la matriz de confusión chunk-a-chunk (FP/FN del judge CP).
  Si algún caso "consuntado" resultara mal groundeado en la matriz, se corrige en v2.1.
- El run de v2 con `eval_rag --set` queda pendiente de lanzamiento (requiere endpoint
  libre; se propose al usuario tras terminar la cadena actual).