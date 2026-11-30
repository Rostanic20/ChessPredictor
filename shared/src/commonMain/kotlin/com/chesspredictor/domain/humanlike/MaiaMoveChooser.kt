package com.chesspredictor.domain.humanlike

import com.chesspredictor.domain.entities.ChessMove
import com.chesspredictor.domain.entities.GameState
import com.chesspredictor.domain.usecases.ChessRulesEngine
import com.chesspredictor.utils.ChessLogger
import kotlinx.coroutines.CancellationException
import kotlin.math.ln
import kotlin.random.Random

data class HumanChoice(val move: ChessMove, val difficulty: MoveDifficulty)

class MaiaMoveChooser(
    private val predictor: HumanMovePredictor,
    private val rules: ChessRulesEngine = ChessRulesEngine(),
    private val random: Random = Random.Default
) {
    suspend fun choose(history: List<String>, selfElo: Int, oppoElo: Int, judge: MoveJudge? = null): HumanChoice? {
        val fen = history.last()
        val state = rules.parseGameState(fen)
        val legal = rules.getLegalMoves(state).associateBy { it.toUci() }
        if (legal.isEmpty()) return null
        val model = MaiaPolicy.distribution(predictor.logits(history, selfElo, oppoElo), legal.keys.toList(), MaiaEncoding.blackToMove(fen))
        val entropy = -model.values.sumOf { if (it > 0) it * ln(it) else 0.0 }
        val chosen = pick(model, state, legal, judge)
        return HumanChoice(legal.getValue(chosen), MoveDifficulty(model.getValue(chosen), entropy))
    }

    private suspend fun pick(model: Map<String, Double>, state: GameState, legal: Map<String, ChessMove>, judge: MoveJudge?): String {
        var candidates = model
        repeat(MAX_VETOES) {
            val uci = sample(candidates)
            if (judge == null || model.getValue(uci) >= SUSPICIOUS_PROBABILITY) return uci
            if (!isBlunder(judge, state, legal.getValue(uci))) return uci
            val rest = candidates - uci
            if (rest.isEmpty()) return uci
            val total = rest.values.sum()
            candidates = rest.mapValues { it.value / total }
        }
        return candidates.maxBy { it.value }.key
    }

    private suspend fun isBlunder(judge: MoveJudge, state: GameState, move: ChessMove): Boolean {
        val after = rules.makeMove(state, move) ?: return false
        return try {
            judge.winChanceLoss(state, after) > BLUNDER_LOSS
        } catch (e: CancellationException) {
            throw e
        } catch (e: Exception) {
            ChessLogger.warning(TAG, "Move judge failed, keeping the move: ${e.message}")
            false
        }
    }

    private fun sample(distribution: Map<String, Double>): String {
        var remaining = random.nextDouble()
        for ((uci, probability) in distribution) {
            remaining -= probability
            if (remaining <= 0) return uci
        }
        return distribution.maxBy { it.value }.key
    }

    private companion object {
        const val TAG = "MaiaMoveChooser"
        const val SUSPICIOUS_PROBABILITY = 0.02
        const val BLUNDER_LOSS = 0.15
        const val MAX_VETOES = 4
    }
}
