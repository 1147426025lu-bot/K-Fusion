cmake_minimum_required(VERSION 3.10)
project(KFusion CXX C)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

# 寻找 LLVM 和 Clang 依赖
find_package(LLVM REQUIRED CONFIG)
option(KF_LET_PASS_ONLY "Build the LET optimization plugin without Clang tooling" OFF)
add_library(KFusionLETJointPass MODULE backend/pass/KFusionLETJointPass.cpp)
target_include_directories(KFusionLETJointPass SYSTEM PRIVATE ${LLVM_INCLUDE_DIRS})
target_compile_options(KFusionLETJointPass PRIVATE -fno-rtti)
set_target_properties(KFusionLETJointPass PROPERTIES PREFIX "" POSITION_INDEPENDENT_CODE ON)
if(TARGET LLVM)
    target_link_libraries(KFusionLETJointPass PRIVATE LLVM)
endif()
if(KF_LET_PASS_ONLY)
    return()
endif()
find_package(Clang REQUIRED CONFIG)

include_directories(${LLVM_INCLUDE_DIRS} ${CLANG_INCLUDE_DIRS})
link_directories(${LLVM_LIBRARY_DIRS})
add_definitions(${LLVM_DEFINITIONS})

# 【核心修复】禁用 RTTI，以匹配 LLVM 默认编译选项
add_compile_options(-fno-rtti)

# 1. 编译主工具 plc_ast
add_executable(plc_ast frontend/ast/ast_tool__AST工具.cpp)
target_link_libraries(plc_ast PRIVATE
    clangTooling
    clangFrontend
    clangRewrite
    clangAST
    clangASTMatchers
    clangParse
    clangSema
    clangBasic
    clangLex
    clangSerialization
    ${LLVM_AVAILABLE_LIBS}
)

# 2. 编译后端 Pass 插件
add_library(PLCLowJitterPass MODULE backend/pass/PLCLowJitterPass__低抖动Pass.cpp)
target_compile_definitions(PLCLowJitterPass PRIVATE ${LLVM_DEFINITIONS})
set_target_properties(PLCLowJitterPass PROPERTIES
    POSITION_INDEPENDENT_CODE ON
    C_VISIBILITY_PRESET default
    CXX_VISIBILITY_PRESET default
    PREFIX ""
)

# --- K-Fusion kernelization Pass (KFusionPass.so; PLCFusionPass.so symlink for compat) ---
add_library(KFusionPass MODULE
    backend/pass/PLCFusionPass__内核化Pass.cpp
    backend/pass/PLCFusionFixedPoint__定点Pass.cpp
    backend/pass/KFusionWCETSchedulePass__函数级WCET.cpp)
target_include_directories(KFusionPass PRIVATE backend/pass)
set_target_properties(KFusionPass PROPERTIES
    CXX_STANDARD 17
    PREFIX ""
)
add_custom_command(TARGET KFusionPass POST_BUILD
    COMMAND ${CMAKE_COMMAND} -E create_symlink KFusionPass.so PLCFusionPass.so
    WORKING_DIRECTORY ${CMAKE_BINARY_DIR}
    COMMENT "Symlink PLCFusionPass.so -> KFusionPass.so (backward compat)"
)
