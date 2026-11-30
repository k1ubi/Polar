"""Polymarket BTC Up/Down pair trading.

client.py            Gamma/CLOB client, fee model, paper + live executors
pair_scanner.py      Y_pair = 1/(c_up + c_down) − 1 scanner (fees included)
beta_calibration.py  logit p = α + β ln q − γ ln(1−q), fit on resolved markets
position_manager.py  opens pairs, completes / manages unmatched legs, settles
__main__.py          CLI: python -m Core.polymarket_pairs {scan,calibrate,run,status}
"""
