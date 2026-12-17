# Incremental swap for the prefetcher study.
#
# Loads a finished full-chip synthesis database (the parent), replaces one prefetcher instance by a netlist that was
# synthesized on its own (the child), optionally re-optimizes, and writes the same reports as a normal synthesis run.
# Variables set by pf.py before sourcing:
#   pf_parent_db   <parent>/syn-rundir/pre_run_genus
#   pf_top         top design name
#   pf_inst        instance path below the top, e.g. system/.../dcache/spf
#   pf_child_v     child netlist with every module renamed pfinc_<name> ("" = no swap: control run)
#   pf_child_top   pfinc_<child module>
#   pf_opt         none  = swap and report only (the child netlist timed in context)
#                  local = syn_opt with every module outside the prefetcher preserved
#                  all   = syn_opt on the whole chip
#   pf_view        setup analysis view, for write_sdc
#   pf_extra_libs  {library_set {lib ...} ...}: libraries of the child's memory macros that the parent database does
#                  not have (macro models are generated per config)
# Genus reports many failures (unresolved cells, a bad change_link) as "Error" messages without raising a Tcl error, so
# each step is checked by its effect, and any failure ends the run with exit code 2.
proc pf_step {what body} {
  set t0 [clock seconds]
  if {[catch {uplevel 1 $body} err]} { puts "PFSTUDY-ERROR: $what: $err"; return 0 }
  puts "PFSTUDY-STEP: $what [expr {[clock seconds] - $t0}] s"
  return 1
}

proc pf_fail {msg} { puts "PFSTUDY-ERROR: $msg"; exit 2 }

if {![pf_step read_db { read_db $pf_parent_db }]} { exit 2 }
set pf_hi hinst:$pf_top/$pf_inst
puts "PFSTUDY: parent instance $pf_hi module [get_db $pf_hi .module.name] area [get_db $pf_hi .area]"
puts "PFSTUDY: parent design area [get_db design:$pf_top .area] slack [get_db design:$pf_top .slack_max]"

if {$pf_child_v ne ""} {
  foreach {pf_ls pf_libs} $pf_extra_libs {
    if {![pf_step "update_library_set $pf_ls (+[llength $pf_libs])" {
      update_library_set -name $pf_ls -timing [concat [get_db library_set:$pf_ls .library_files] $pf_libs] }]} { exit 2 }
  }
  puts "PFSTUDY: after library update: design area [get_db design:$pf_top .area] slack [get_db design:$pf_top .slack_max]"
  if {![pf_step read_netlist { read_netlist $pf_child_v -top $pf_child_top }]} { exit 2 }
  if {[llength [get_db designs $pf_child_top]] != 1} { pf_fail "read_netlist did not create design $pf_child_top" }
  if {![pf_step change_link { change_link -instances $pf_hi -design_name design:$pf_child_top -lenient }]} { exit 2 }
  if {[get_db $pf_hi .module.name] ne $pf_child_top} { pf_fail "change_link left $pf_hi on module [get_db $pf_hi .module.name]" }
}
current_design $pf_top
puts "PFSTUDY: linked instance module [get_db $pf_hi .module.name] area [get_db $pf_hi .area]"
check_design -unresolved -undriven -multiple_driver > pfstudy_check.rpt
set pf_unres [expr {[llength [get_db insts -if {.unresolved == true}]] + [llength [get_db hinsts -if {.unresolved == true}]]}]
if {$pf_unres > 0} { pf_fail "$pf_unres unresolved instances after the swap, see pfstudy_check.rpt" }
write_db -to_file pre_pf_inc_opt
write_reports -directory reports -tag linked
puts "PFSTUDY: linked design area [get_db design:$pf_top .area] slack [get_db design:$pf_top .slack_max]"

if {$pf_opt eq "local"} {
  set pf_free [concat [get_db $pf_hi .module] [get_db [get_db hinsts -if ".name == $pf_inst/*"] .module]]
  foreach m [get_db modules] { if {[lsearch -exact $pf_free $m] < 0} { set_db $m .preserve true } }
  puts "PFSTUDY: preserved [llength [get_db modules -if {.preserve == true}]] modules, free [llength $pf_free]"
}
if {$pf_opt ne "none"} { pf_step syn_opt { syn_opt $pf_top } }

write_reports -directory reports -tag final
report_timing -unconstrained -max_paths 50 > reports/final_unconstrained.rpt
write_hdl > $pf_top.mapped.v
write_sdc -view $pf_view > $pf_top.mapped.sdc
write_db -to_file pre_run_genus
puts "PFSTUDY: final design area [get_db design:$pf_top .area] slack [get_db design:$pf_top .slack_max]"
quit
