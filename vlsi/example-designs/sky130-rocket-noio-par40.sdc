# PAR clock override: the synthesized SDC carries the 38 ns synthesis clock; restore the real 40 ns target.
create_clock -name clock -period 40.0 -waveform {0.0 20.0} [get_ports clock]
set_clock_uncertainty -setup 2.0 [get_clocks clock]
set_clock_uncertainty -hold 0.2 [get_clocks clock]
