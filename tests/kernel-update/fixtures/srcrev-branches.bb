KBRANCH ?= "v6.18/standard/base"
KBRANCH:qemuppc ?= "v6.18/standard/qemuppc"
KBRANCH:qemuarm := "${KBRANCH_PREFIX}/arm-versatile-926ejs"
KBRANCH:class-devupstream = "v6.18/base"

# The pinned sha also shows up in this comment: e280c895274949f8e71b2fb1b738158597e1bfb7
SRCREV_machine ?= "e280c895274949f8e71b2fb1b738158597e1bfb7"
SRCREV_machine:qemux86 ?= "e280c895274949f8e71b2fb1b738158597e1bfb7"
SRCREV_machine:qemuppc ?= "e280c895274949f8e71b2fb1b738158597e1bfb7"
SRCREV_machine:qemuarm ?= "e280c895274949f8e71b2fb1b738158597e1bfb7"
SRCREV_machine:class-devupstream ?= "e280c895274949f8e71b2fb1b738158597e1bfb7"
SRCREV_meta ?= "e280c895274949f8e71b2fb1b738158597e1bfb7"
