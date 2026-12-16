# Boundary extraction for the prefetcher study.
#
# Run in its own Genus session after synthesis, on the saved database, so it can never disturb the
# synthesis outputs and can be re-run:
#     read_db <syn-rundir>/pre_run_genus
#     set pf_extract_specs { {<instance path below the top> <tag>} ... }
#     source pf_extract.tcl
# Instances are named by path, not module: identical prefetchers in two slots share one module.
# For every instance, writes pfstudy/<tag>.<n>.*:
#     area.rpt          cell and net area of the instance, three levels deep
#     boundary_opt.rpt  what boundary optimization changed on its pins
#     pins.tsv          worst setup slack through every pin
#     timing_{in,out,internal}.rpt   worst paths entering, leaving and inside the instance
#     derived.<view>.sdc  the instance's in-context constraints (create_derived_design -sdc_only)

proc pf_try {what body} {
  if {[catch {uplevel 1 $body} err]} { puts "PFSTUDY-WARN: $what: $err"; return 0 }
  return 1
}

file mkdir pfstudy
set pf_views [get_db analysis_views .name]
set pf_sum [open pfstudy/extract_summary.tsv w]
puts $pf_sum "tag\thinst\tmodule\tarea_um2\tboundary_opto\tpins_in\tpins_out"
set pf_todo {}
foreach pf_spec $pf_extract_specs {
  lassign $pf_spec pf_pat pf_tag
  set pf_n 0
  set pf_his [get_db hinsts -if ".name == $pf_pat"]
  if {[llength $pf_his] == 0} { set pf_his [get_db hinsts -if ".name == */$pf_pat"] }
  if {[llength $pf_his] != 1} { puts "PFSTUDY-ERROR: extract: [llength $pf_his] instances match $pf_pat" }
  foreach pf_hi $pf_his {
    set pf_b pfstudy/$pf_tag.$pf_n
    incr pf_n
    set pf_hn [get_db $pf_hi .name]
    set pf_mod [get_db $pf_hi .module]
    set pf_in [get_db $pf_hi .hpins -if {.direction == in}]
    set pf_out [get_db $pf_hi .hpins -if {.direction == out}]
    puts $pf_sum "$pf_tag\t$pf_hn\t[get_db $pf_mod .name]\t[get_db $pf_hi .area]\t[get_db $pf_mod .boundary_opto]\t[llength $pf_in]\t[llength $pf_out]"
    pf_try area { report_area -hinst $pf_hi -depth 3 > $pf_b.area.rpt }
    pf_try boundary_opt { report_boundary_opt $pf_hi > $pf_b.boundary_opt.rpt }
    pf_try pins {
      set f [open $pf_b.pins.tsv w]
      puts $f "pin\tdirection\tslack_ps"
      foreach p [concat $pf_in $pf_out] { puts $f "[get_db $p .base_name]\t[get_db $p .direction]\t[get_db $p .slack_max]" }
      close $f
    }
    pf_try timing_in { report_timing -through $pf_in -max_paths 20 > $pf_b.timing_in.rpt }
    pf_try timing_out { report_timing -through $pf_out -max_paths 20 > $pf_b.timing_out.rpt }
    pf_try timing_internal {
      set regs [get_db insts -if ".name == $pf_hn/* && .is_sequential"]
      report_timing -from $regs -to $regs -max_paths 20 > $pf_b.timing_internal.rpt
    }
    lappend pf_todo $pf_hi $pf_b
  }
}
close $pf_sum

# Derived designs last: creating one leaves the session without a current design.
set pf_k 0
foreach {pf_hi pf_b} $pf_todo {
  set pf_dn pfderived_$pf_k
  incr pf_k
  if {[pf_try derive { create_derived_design -name $pf_dn -sdc_only $pf_hi }]} {
    foreach v $pf_views {
      pf_try "write_sdc $v" { write_sdc -view analysis_view:$pf_dn/$v $pf_dn > $pf_b.derived.$v.sdc }
    }
  }
}
puts "PFSTUDY: extract done"
