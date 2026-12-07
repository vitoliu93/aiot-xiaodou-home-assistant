cmake_minimum_required(VERSION 3.20)
project(xiaodou_rtc_bridge CXX)
set(CMAKE_CXX_STANDARD 17)

add_executable(rtc_bridge src/main.cpp)
# TODO(POC-3): link VolcEngineRTC from third_party/
